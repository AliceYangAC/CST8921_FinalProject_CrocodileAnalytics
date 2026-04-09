# =============================================================================
# Azure Crocodile Data Platform — Terraform (FinOps / Student Tier)
# =============================================================================

terraform {
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.100"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.5"
    }
  }
}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = true
      recover_soft_deleted_key_vaults = true
    }
    cognitive_account {
      purge_soft_delete_on_destroy = true
    }
    resource_group {
      prevent_deletion_if_contains_resources = false
    }
  }
}

data "azurerm_client_config" "current" {}

# ── VARIABLES ───────────────────────────────────────────────────────────────

variable "location" {
  type    = string
  default = "eastus2"
}

variable "sql_location" {
  type    = string
  default = "canadacentral"
}

variable "prefix" {
  type    = string
  default = "croc"
}

variable "sql_admin_password" {
  type      = string
  sensitive = true
  default   = "Password123!" # Note: For production, use a more secure method to manage secrets.
}

variable "deployer_object_id" {
  type = string
}

# ── RESOURCE GROUP & UTILS ──────────────────────────────────────────────────

resource "random_string" "suffix" {
  length  = 6
  special = false
  upper   = false
}

resource "azurerm_resource_group" "rg" {
  name     = "${var.prefix}-rg"
  location = var.location
}

# ── STORAGE ─────────────────────────────────────────────────────────────────

resource "azurerm_storage_account" "adls" {
  name                     = "${var.prefix}adls${random_string.suffix.result}"
  resource_group_name      = azurerm_resource_group.rg.name
  location                 = azurerm_resource_group.rg.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
  account_kind             = "StorageV2"
  is_hns_enabled           = true
  min_tls_version          = "TLS1_2"
  shared_access_key_enabled = true
}

resource "azurerm_storage_container" "containers" {
  for_each              = toset(["bronze", "silver", "gold"])
  name                  = each.key
  storage_account_name  = azurerm_storage_account.adls.name
  container_access_type = "private"
}

resource "azurerm_role_assignment" "deployer_adls" {
  scope                = azurerm_storage_account.adls.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = var.deployer_object_id
}

# ── KEY VAULT ───────────────────────────────────────────────────────────────

resource "azurerm_key_vault" "kv" {
  name                      = "${var.prefix}-kv-${random_string.suffix.result}"
  location                  = azurerm_resource_group.rg.location
  resource_group_name       = azurerm_resource_group.rg.name
  tenant_id                 = data.azurerm_client_config.current.tenant_id
  sku_name                  = "standard"
  soft_delete_retention_days = 7
  enable_rbac_authorization = true
}

resource "azurerm_role_assignment" "kv_deployer" {
  scope                = azurerm_key_vault.kv.id
  role_definition_name = "Key Vault Administrator"
  principal_id         = var.deployer_object_id
}

# ── EVENT HUB ───────────────────────────────────────────────────────────────

resource "azurerm_eventhub_namespace" "evhns" {
  name                = "${var.prefix}-evhns-${random_string.suffix.result}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  sku                 = "Basic"
  capacity            = 1
}

resource "azurerm_eventhub" "evh" {
  name                = "crocodile-stream"
  namespace_name      = azurerm_eventhub_namespace.evhns.name
  resource_group_name = azurerm_resource_group.rg.name
  partition_count     = 2
  message_retention   = 1
}

resource "azurerm_eventhub_authorization_rule" "evh_send" {
  name                = "simulator-send"
  namespace_name      = azurerm_eventhub_namespace.evhns.name
  eventhub_name       = azurerm_eventhub.evh.name
  resource_group_name = azurerm_resource_group.rg.name
  send                = true
}

resource "azurerm_key_vault_secret" "evh_conn" {
  name         = "eventhub-send-conn-str"
  value        = azurerm_eventhub_authorization_rule.evh_send.primary_connection_string
  key_vault_id = azurerm_key_vault.kv.id
  depends_on   = [azurerm_role_assignment.kv_deployer]
}

# ── STREAM ANALYTICS ────────────────────────────────────────────────────────

resource "azurerm_stream_analytics_job" "asa" {
  name                                     = "${var.prefix}-asa"
  resource_group_name                      = azurerm_resource_group.rg.name
  location                                 = azurerm_resource_group.rg.location
  compatibility_level                      = "1.2"
  data_locale                              = "en-US"
  events_late_arrival_max_delay_in_seconds = 10
  events_out_of_order_max_delay_in_seconds = 10
  events_out_of_order_policy               = "Adjust"
  output_error_policy                      = "Drop"
  streaming_units                          = 1

  identity {
    type = "SystemAssigned"
  }

  transformation_query = <<QUERY
SELECT habitat_type, AVG(observed_weight_kg) AS avg_weight_kg, AVG(observed_length_m) AS avg_length_m, COUNT(*) AS observation_count, System.Timestamp() AS window_end
INTO [adls-output] 
FROM [eventhub-input] TIMESTAMP BY EventEnqueuedUtcTime 
GROUP BY habitat_type, TumblingWindow(minute, 5)
QUERY
}

resource "azurerm_stream_analytics_stream_input_eventhub" "asa_in" {
  name                         = "eventhub-input"
  stream_analytics_job_name    = azurerm_stream_analytics_job.asa.name
  resource_group_name          = azurerm_stream_analytics_job.asa.resource_group_name
  eventhub_consumer_group_name = "$Default"
  eventhub_name                = azurerm_eventhub.evh.name
  servicebus_namespace         = azurerm_eventhub_namespace.evhns.name
  authentication_mode          = "Msi"
  
  serialization {
    type     = "Json"
    encoding = "UTF8"
  }
}

resource "azurerm_stream_analytics_output_blob" "asa_out" {
  name                      = "adls-output"
  stream_analytics_job_name = azurerm_stream_analytics_job.asa.name
  resource_group_name       = azurerm_stream_analytics_job.asa.resource_group_name
  storage_account_name      = azurerm_storage_account.adls.name
  storage_container_name    = "gold"
  path_pattern              = "stream/{date}/{time}"
  date_format               = "yyyy/MM/dd"
  time_format               = "HH"
  authentication_mode       = "Msi"

  serialization {
    type            = "Json"
    encoding        = "UTF8"
    format          = "LineSeparated"
  }
}

resource "azurerm_role_assignment" "asa_evh" {
  scope                = azurerm_eventhub.evh.id
  role_definition_name = "Azure Event Hubs Data Receiver"
  principal_id         = azurerm_stream_analytics_job.asa.identity[0].principal_id
}

resource "azurerm_role_assignment" "asa_adls" {
  scope                = azurerm_storage_account.adls.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_stream_analytics_job.asa.identity[0].principal_id
}

# ── AZURE SQL DATABASE ──────────────────────────────────────────────────────

resource "azurerm_mssql_server" "sqlserver" {
  name                         = "${var.prefix}-sql-${random_string.suffix.result}"
  resource_group_name          = azurerm_resource_group.rg.name
  location                     = var.sql_location
  version                      = "12.0"
  administrator_login          = "sqladminuser"
  administrator_login_password = var.sql_admin_password
}

resource "azurerm_mssql_firewall_rule" "sql_fw" {
  name             = "AllowAzureServices"
  server_id        = azurerm_mssql_server.sqlserver.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_mssql_database" "sqldb" {
  name                        = "crocodiledb"
  server_id                   = azurerm_mssql_server.sqlserver.id
  sku_name                    = "GP_S_Gen5_1"
  auto_pause_delay_in_minutes = 60 # Fixed: Terraform requires >= 60
  min_capacity                = 0.5
}

# ── AZURE DATA FACTORY ──────────────────────────────────────────────────────

resource "azurerm_data_factory" "adf" {
  name                = "${var.prefix}-adf-${random_string.suffix.result}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  
  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_data_factory_linked_service_data_lake_storage_gen2" "adf_adls" {
  name                  = "LS_ADLS_MSI"
  data_factory_id       = azurerm_data_factory.adf.id
  url                   = azurerm_storage_account.adls.primary_dfs_endpoint
  use_managed_identity  = true
}

resource "azurerm_data_factory_linked_service_azure_sql_database" "adf_sql" {
  name              = "LS_AzureSQL"
  data_factory_id   = azurerm_data_factory.adf.id
  connection_string = "Server=tcp:${azurerm_mssql_server.sqlserver.fully_qualified_domain_name},1433;Database=${azurerm_mssql_database.sqldb.name};User ID=${azurerm_mssql_server.sqlserver.administrator_login};Password=${var.sql_admin_password};Encrypt=True;Connection Timeout=30;"
}

resource "azurerm_role_assignment" "adf_adls" {
  scope                = azurerm_storage_account.adls.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_data_factory.adf.identity[0].principal_id
}

# ── AZURE MACHINE LEARNING ──────────────────────────────────────────────────

resource "azurerm_log_analytics_workspace" "law" {
  name                = "${var.prefix}-law-${random_string.suffix.result}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
}

resource "azurerm_application_insights" "appi" {
  name                = "${var.prefix}-appi-${random_string.suffix.result}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  application_type    = "web"
  workspace_id        = azurerm_log_analytics_workspace.law.id # Explicitly linked
}

resource "azurerm_storage_account" "aml_storage" {
  name                     = "${var.prefix}aml${random_string.suffix.result}"
  resource_group_name      = azurerm_resource_group.rg.name
  location                 = azurerm_resource_group.rg.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
}

resource "azurerm_machine_learning_workspace" "aml" {
  name                          = "${var.prefix}-aml-${random_string.suffix.result}"
  location                      = azurerm_resource_group.rg.location
  resource_group_name           = azurerm_resource_group.rg.name
  application_insights_id       = azurerm_application_insights.appi.id
  key_vault_id                  = azurerm_key_vault.kv.id
  storage_account_id            = azurerm_storage_account.aml_storage.id
  
  public_network_access_enabled = true # Added to fix the VNET error
  
  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_machine_learning_compute_instance" "aml_ci" {
  name                          = "croc-ci"
  # location line removed to fix the deprecation warning
  machine_learning_workspace_id = azurerm_machine_learning_workspace.aml.id
  virtual_machine_size          = "Standard_DS11_v2"
}

# ── AZURE AI FOUNDRY ────────────────────────────────────────────────────────

resource "azurerm_cognitive_account" "foundry" {
  name                          = "${var.prefix}-foundry-${random_string.suffix.result}"
  location                      = azurerm_resource_group.rg.location
  resource_group_name           = azurerm_resource_group.rg.name
  kind                          = "OpenAI" # Fixed: Terraform strictly requires this enum
  sku_name                      = "S0"
  public_network_access_enabled = true

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_deployment" "gpt41mini" {
  name                 = "gpt-4.1-mini"
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  
  model {
    format  = "OpenAI"
    name    = "gpt-4.1-mini"
    version = "2025-04-14"
  }

  scale {
    type     = "DataZoneStandard" 
    capacity = 10
  }
}

resource "azurerm_key_vault_secret" "foundry_endpoint" {
  name         = "foundry-endpoint"
  value        = azurerm_cognitive_account.foundry.endpoint
  key_vault_id = azurerm_key_vault.kv.id
  depends_on   = [azurerm_role_assignment.kv_deployer]
}

resource "azurerm_key_vault_secret" "foundry_key" {
  name         = "foundry-api-key"
  value        = azurerm_cognitive_account.foundry.primary_access_key
  key_vault_id = azurerm_key_vault.kv.id
  depends_on   = [azurerm_role_assignment.kv_deployer]
}

resource "azurerm_role_assignment" "foundry_adls" {
  scope                = azurerm_storage_account.adls.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_cognitive_account.foundry.identity[0].principal_id
}

# ── OUTPUTS ─────────────────────────────────────────────────────────────────

output "adlsAccountName" {
  value = azurerm_storage_account.adls.name
}

output "adlsAccountKey" {
  value     = azurerm_storage_account.adls.primary_access_key
  sensitive = true
}

output "keyVaultName" {
  value = azurerm_key_vault.kv.name
}

output "amlWorkspaceName" {
  value = azurerm_machine_learning_workspace.aml.name
}

output "sqlServerEndpoint" {
  value = azurerm_mssql_server.sqlserver.fully_qualified_domain_name
}

output "sqlDatabaseName" {
  value = azurerm_mssql_database.sqldb.name
}