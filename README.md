# CST8921 - Final Project: Crocodile Prediction Data Platform

**Stack:** Terraform, ADLS Gen2 (bronze/silver/gold/reference), Event Hubs, Stream Analytics, ADF, Azure ML, Azure AI Foundry (gpt-4.1-mini), Azure SQL, Key Vault, Power BI

**Data flow:**
```
crocodile_dataset.csv ──► ADLS reference/          ◄─── ground truth (upload once)
                               │
                               │ (ADF joins on habitat_type + age_class)
                               ▼
crocodile_simulator.py ──► Event Hubs ──► Stream Analytics ──► ADLS gold/  (real-time aggregates)
  [emits: habitat, age,          │
   length, weight, sex, date]    ▼
                          ADLS bronze/  ──► ADF Mapping Data Flow ──► ADLS silver/
                                            (joins reference CSV)           │
                                                                       Azure ML notebook
                                                                  (crocodile_classifier.py)
                                                                   GPT predicts:
                                                                     - common_name
                                                                     - scientific_name
                                                                     - family / genus
                                                                     - conservation_status
                                                                     - predicted_country  ← new
                                                                   Validated against dataset
                                                                            │
                                                               Azure SQL (classifications + validation flags)
                                                                            │
                                                                        Power BI
```

### What the simulator emits vs. what the AI predicts

The simulator emits only directly observable field measurements: what a field researcher could record without knowing the species:

| Field                 | Source             |
| --------------------- | ------------------ |
| `observed_length_m`   | Simulator          |
| `observed_weight_kg`  | Simulator          |
| `age_class`           | Simulator          |
| `sex`                 | Simulator          |
| `habitat_type`        | Simulator          |
| `date_of_observation` | Simulator          |
| `common_name`         | **GPT prediction** |
| `scientific_name`     | **GPT prediction** |
| `family`, `genus`     | **GPT prediction** |
| `conservation_status` | **GPT prediction** |
| `predicted_country`   | **GPT prediction** |

### How `crocodile_dataset.csv` is used

`crocodile_dataset.csv` contains 1,000 labelled observations across 18 species and 47 countries. It grounds GPT's predictions and provides the validation signal. The lookup key is `(habitat_type, age_class)`: the two fields the simulator always emits.

**1. ADF reference join:** The CSV is uploaded to `ADLS reference/` and joined in the Mapping Data Flow against incoming bronze observations on `habitat_type` + `age_class`. The silver output includes `reference_scientific_name` and `reference_countries`: the species and countries the dataset associates with that habitat/age pair.

**2. GPT grounding + dual validation in `crocodile_classifier.py`:** Before calling the model, `get_dataset_candidates()` looks up both the candidate species and candidate countries for the observation's `(habitat_type, age_class)` key. Both lists are injected into the GPT prompt. After the model responds, two flags are set:
- `species_validated`: `True` if GPT's `scientific_name` is in the candidate species list
- `country_validated`: `True` if GPT's `predicted_country` is in the candidate countries list

Both flags plus the candidate lists are written to SQL, so Power BI can report accuracy independently for species and country predictions.

---

## 1. Prerequisites

- Azure CLI ≥ 2.60, Terraform ≥ 1.6
- Python 3.10+, packages: `azure-eventhub azure-keyvault-secrets azure-identity openai pandas`
- Active Azure subscription with Contributor access

```bash
az login
az account set --subscription "<your-subscription-id>"
```

---

## 2. Deploy Infrastructure

```bash
terraform init

export TF_VAR_deployer_object_id=$(az ad signed-in-user show --query id -o tsv)
export TF_VAR_sql_admin_password="Password123!"

terraform apply -auto-approve
```

Note the outputs:

```bash
terraform output -json > outputs.json
```

> **Key outputs:**
> - `adlsAccountName` -> e.g. `crocadlsab12cd`
> - `keyVaultName` -> e.g. `croc-kv-ab12cd`
> - `sqlServerEndpoint` -> e.g. `croc-sql-ab12cd.database.windows.net`

---

## 3. Post-Deployment Setup (in order)

### Step 1: Upload the Reference Dataset

```bash
ADLS_NAME="<adlsAccountName from terraform output>"

az storage container create \
  --account-name $ADLS_NAME \
  --name reference \
  --auth-mode login

az storage blob upload \
  --account-name $ADLS_NAME \
  --container-name reference \
  --name crocodile_dataset.csv \
  --file ./crocodile_dataset.csv \
  --auth-mode login
```

---

### Step 2: Create SQL Tables

1. Portal -> **SQL databases** -> `crocodiledb` -> **Query editor (preview)**
2. Log in: `sqladminuser` / `Password123!`
3. Run:

```sql
CREATE TABLE dbo.crocodile_observations (
    observation_id      INT,
    observed_length_m   FLOAT,
    observed_weight_kg  FLOAT,
    age_class           NVARCHAR(20),
    sex                 NVARCHAR(10),
    date_of_observation DATE,
    habitat_type        NVARCHAR(100)
    -- note: no country_region column: simulator no longer emits it
);

CREATE TABLE dbo.crocodile_classifications (
    observation_id       INT,
    common_name          NVARCHAR(100),
    scientific_name      NVARCHAR(100),
    family               NVARCHAR(50),
    genus                NVARCHAR(50),
    conservation_status  NVARCHAR(50),
    predicted_country    NVARCHAR(100),   -- GPT's country prediction
    confidence           INT,
    reasoning            NVARCHAR(500),
    -- Validation fields
    candidate_species    NVARCHAR(500),   -- comma-separated species from reference CSV
    candidate_countries  NVARCHAR(500),   -- comma-separated countries from reference CSV
    species_validated    BIT,             -- 1 = GPT species matched dataset, 0 = diverged, NULL = no data
    country_validated    BIT,             -- 1 = GPT country matched dataset, 0 = diverged, NULL = no data
    validation_note      NVARCHAR(1000),
    classified_at        DATETIME2 DEFAULT GETDATE()
);
```

---

### Step 3: Start Stream Analytics

1. Portal -> **Stream Analytics jobs** -> `croc-asa` -> **Start** -> **Now** -> **Start**
2. Leave running. Writes 5-minute windowed aggregates (grouped by `habitat_type`) to `ADLS gold/stream/`

---

### Step 4: Build the ADF Pipeline (Bronze -> Silver with Reference Join)

1. Portal -> **Data factories** -> `croc-adf-xxxxxx` -> **Launch Studio**

2. **Create datasets** (`LS_ADLS_MSI` linked service already exists from Terraform):

   | Name           | Format        | Container   | Path                        |
   | -------------- | ------------- | ----------- | --------------------------- |
   | `DS_Bronze`    | JSON          | `bronze`    | *(wildcard)*                |
   | `DS_Silver`    | JSON          | `silver`    | `cleaned_observations.json` |
   | `DS_Reference` | DelimitedText | `reference` | `crocodile_dataset.csv`     |

   For `DS_Reference`: tick **First row as header**.

3. **Create Mapping Data Flow** (`DF_BronzeToSilver`):
   - Add **Source** -> `DS_Bronze` (stream name: `bronzeStream`)
   - Add **Source** -> `DS_Reference` (stream name: `referenceStream`)
   - Add **Join** transformation:
     - Left: `bronzeStream`, Right: `referenceStream`
     - Join type: **Left outer**
     - Conditions:
       - `habitat_type == {Habitat Type}`
       - `age_class == {Age Class}`
   - Add **Select** transformation: keep all bronze columns, add from reference:
     - `{Scientific Name}` -> rename to `reference_scientific_name`
     - `{Country/Region}` -> rename to `reference_country`
   - Add **Sink** -> `DS_Silver`
   - Click **Publish all**

4. **Create Pipeline** (`PL_BronzeToSilver`):
   - New pipeline -> drag **Data flow** -> select `DF_BronzeToSilver`
   - Click **Debug** to test (populate bronze first by running the simulator)

---

### Step 5: Set Up Azure ML

1. Portal -> **Machine learning** -> `croc-aml-xxxxxx` -> **Launch studio**
2. **Compute** -> confirm `croc-ci` shows **Running** (may take 5 min)
3. **Notebooks** -> **+** -> **Create new file** -> Notebook (.ipynb) -> name: `classify.ipynb`
4. Upload `crocodile_classifier.py` AND `crocodile_dataset.csv` to the same folder

5. Test classification:

```python
import pandas as pd
from azure.identity import DefaultAzureCredential
from crocodile_classifier import classify_batch

adls_account = "<adlsAccountName from terraform output>"

cred = DefaultAzureCredential()
file_path = f"abfss://silver@{adls_account}.dfs.core.windows.net/cleaned_observations.json"
df = pd.read_json(file_path, storage_options={"credential": cred})

observations = df.to_dict("records")
results = classify_batch(observations[:5])

for r in results:
    print(
        r.get("scientific_name"),
        "|", r.get("predicted_country"),
        "| species_validated:", r.get("species_validated"),
        "| country_validated:", r.get("country_validated"),
    )
```

6. Write results to SQL:

```python
import pyodbc

sql_endpoint = "<sqlServerEndpoint from terraform output>"
conn = pyodbc.connect(
    f"Driver={{ODBC Driver 18 for SQL Server}};"
    f"Server={sql_endpoint},1433;Database=crocodiledb;"
    f"UID=sqladminuser;PWD=Password123!;Encrypt=yes;"
)
cursor = conn.cursor()

for i, row in enumerate(results):
    cursor.execute(
        "INSERT INTO dbo.crocodile_classifications "
        "(observation_id, common_name, scientific_name, family, genus, "
        "conservation_status, predicted_country, confidence, reasoning, "
        "candidate_species, candidate_countries, "
        "species_validated, country_validated, validation_note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        i,
        row.get("common_name"),
        row.get("scientific_name"),
        row.get("family"),
        row.get("genus"),
        row.get("conservation_status"),
        row.get("predicted_country"),
        row.get("confidence"),
        row.get("reasoning"),
        ", ".join(row.get("candidate_species") or []),
        ", ".join(row.get("candidate_countries") or []),
        row.get("species_validated"),
        row.get("country_validated"),
        row.get("validation_note"),
    )

conn.commit()
conn.close()
print(f"Wrote {len(results)} rows to dbo.crocodile_classifications")
```

---

## 4. Run the Full Pipeline End-to-End

**A. Start the simulator:**
```bash
export KEY_VAULT_NAME="<keyVaultName from terraform output>"
python crocodile_simulator.py
```
Run for at least 5 minutes (~150 events). Each event contains habitat, age, length, weight, sex, and date: no country.

**B. Verify Stream Analytics:**
Portal -> `croc-asa` -> **Monitoring**: confirm Input Events and Output Events are climbing.

**C. Trigger ADF pipeline:**
ADF Studio -> `PL_BronzeToSilver` -> **Trigger now**. When **Succeeded**, silver data includes `reference_scientific_name` and `reference_country` columns from the dataset join.

**D. Run ML notebook:**
`classify.ipynb` -> **Run all cells**. Check `species_validated` and `country_validated`: these are your two accuracy signals for the report.

**E. Connect Power BI:**
1. Power BI Desktop -> **Get data** -> **Azure SQL Database**
2. Server: `<sqlServerEndpoint>`, Database: `crocodiledb`, login: `sqladminuser` / `Password123!`
3. Import `dbo.crocodile_classifications`
4. Suggested visuals:
   - Side-by-side bars: `species_validated` rate vs `country_validated` rate (which is harder to predict?)
   - Table: `validated = 0` rows: GPT pick vs candidate list (divergence analysis)
   - Bar: `predicted_country` distribution across all observations
   - Bar: `confidence` score distribution by `scientific_name`

---

## 5. Tear Down

```bash
terraform destroy -auto-approve

az cognitiveservices account purge \
  --name <foundry-resource-name> \
  --resource-group croc-rg \
  --location eastus2

az keyvault purge --name <keyVaultName>
```