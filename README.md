# CST8921 - Final Project: Crocodile Prediction Data Platform

## Azure infra

Terraform, ADLS Gen2 (bronze/silver/gold/reference), Event Hubs, Stream Analytics, ADF, Azure ML, Azure AI Foundry (gpt-4.1-mini), Azure SQL, Key Vault, Power BI

## Architecture Diagram

![alt text](images/image-1.png)

---

## Use Case Overview

This project is a data platform for a crocodile observation scenario. A simulator generates crocodile sightings like how a a field researcher may record them. It provides physical measurements and habitat context only, with no knowledge of the species. Those observations stream into Azure in real time, pass through a bronze/silver/gold medallion architecture [ref](https://www.databricks.com/blog/what-is-medallion-architecture), and processed by GPT-4.1-mini for species identification. The AI's identifications are then validated against the Kaggle reference dataset [ref](https://www.kaggle.com/datasets/zadafiyabhrami/global-crocodile-species-dataset) to evaluate accuracy, finally visualized Power BI.

The goal is to demonstrate an E2E modern data platform based on everything learned in the course so far. This covers real-time ingestion, batch transformation with a reference join, AI integration via Azure AI Foundry, and analytisc reporting.

---

## Data Details

### Simulator Data

The simulator emits only what a field researcher could directly observe, with no species knowledge:

| Field                                               | Source                                        |
| --------------------------------------------------- | --------------------------------------------- |
| `observed_length_m`                                 | Simulator                                     |
| `observed_weight_kg`                                | Simulator                                     |
| `age_class`                                         | Simulator                                     |
| `sex`                                               | Simulator                                     |
| `habitat_type`                                      | Simulator                                     |
| `date_of_observation`                               | Simulator                                     |
| `common_name`, `scientific_name`, `family`, `genus` | **GPT species identification**                |
| `conservation_status`, `predicted_country`          | **Derived from GPT's species identification** |

GPT makes one core judgment: which species does this observation most likely belong to, given the physical measurements and habitat? Everything else follows from that identification. The common name, scientific name, family, and genus are all consistent names for the same animal. The conservation status and most likely country are known attributes of that species, not separate independent guesses. If the species identification is correct, the remaining fields will be correct too. If it is wrong, they will all be wrong together. This is what the validation step measures.

### Kaggle Data

`crocodile_dataset.csv` contains 1000 observations across 18 species and 47 countries. It serves two roles in the pipeline:

1. **ADF Join:** The raw CSV is stored in `ADLS reference/`. When ADF processes a bronze observation, it looks up the observation's `habitat_type` and `age_class` in the CSV and attaches the matching candidate species and candidate countries. The enriched result is written to `ADLS silver/`.

2. **GPT Validation:** Before calling the model, the classifier pulls the candidate species and candidate countries for the observation's `(habitat_type, age_class)` pair and includes them in the prompt as context. After GPT responds, two validation flags are set:

- `species_validated`: `True` if GPT's identified species appears in the candidate species list from the dataset
- `country_validated`: `True` if GPT's predicted country appears in the candidate countries list from the dataset

Because country follows from species, `country_validated` is a second check on the same identification from a geographic angle. Both flags are written to SQL and surfaced in Power BI, allowing the report to analyze where and why the model's results may diverge from the reference data.

---

## Architecture Overview

This project organizes its storage into three progressively cleaner layers, a pattern commonly called the medallion architecture.

1. Bronze is the **raw** layer. Every event the simulator emits arrives here in raw state. It acts as a permanent archive of the original data, so nothing is ever lost if a later transformation step has a bug or needs to be re-run.
2. Silver is the **cleaned** layer. ADF reads from bronze, joins each observation against the Kaggle reference CSV to attach candidate species and countries, and writes the result here. This is the layer the ML notebook reads from: it has everything bronze has, plus the contextual information GPT needs to make a better identification.
3. Gold is the **aggregated** layer. Stream Analytics reads from the Event Hub in real time and writes 5-minute windowed summaries (avg length, average weight, and observation count per habitat type) here. Rather than individual sightings, gold holds pre-computed insights for dashboards without further processing.

The platform follows this medallion storage architecture across four ADLS Gen2 containers, with each layer serving a distinct purpose:

| Layer     | Container    | Contents                                                      |
| --------- | ------------ | ------------------------------------------------------------- |
| Reference | `reference/` | Kaggle CSV, loaded once                                       |
| Bronze    | `bronze/`    | **Raw** event data emitted by the simulator                   |
| Silver    | `silver/`    | **Cleaned** observations enriched with reference candidates   |
| Gold      | `gold/`      | 5-minute tumbling window **aggregates** from Stream Analytics |

**Real-time path:** The simulator sends events to Event Hubs. Stream Analytics reads from Event Hubs and writes 5-minute tumbling window averages (grouped by habitat type) directly to the gold container.

**Batch path:** Raw events land in bronze. ADF's Mapping Data Flow joins bronze observations against the reference CSV on `habitat_type` and `age_class`, producing enriched silver records. An Azure ML notebook then reads from silver, calls GPT-4.1-mini for species identification, validates the results, and writes classifications to Azure SQL.

**Reporting:** Power BI connects to Azure SQL and visualizes species identification accuracy, country accuracy, confidence score distributions, and divergence cases where GPT's identification did not match the reference dataset.

**Security:** All secrets (Event Hub connection strings, AI Foundry endpoint and API key) are stored in Azure Key Vault and retrieved at runtime. No credentials are hardcoded.
