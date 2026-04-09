"""
crocodile_simulator.py
======================
Generates random crocodile observation events and sends them to Azure Event Hub.

All field values are drawn exclusively from the Kaggle Global Crocodile Species
Dataset (1,000 observations, 29 habitat types).

Fields generated (observable only — AI classifies species and predicts country separately):
    - observed_length_m       float  (bounded per age class from dataset)
    - observed_weight_kg      float  (bounded per age class from dataset)
    - age_class               str    (Adult | Subadult | Juvenile | Hatchling)
    - sex                     str    (Male | Female | Unknown)
    - date_of_observation     str    (ISO 8601, random within dataset date range)
    - habitat_type            str    (29 habitat types from dataset)

Fields intentionally EXCLUDED (AI classification/prediction targets):
    Common Name, Scientific Name, Family, Genus, Conservation Status, Country/Region

Setup:
    pip install azure-eventhub azure-keyvault-secrets azure-identity

Run:
    export KEY_VAULT_NAME="croc-kv-xxxxxx"
    python crocodile_simulator.py
"""

import json
import random
import time
import os
from datetime import date, timedelta

from azure.eventhub import EventHubProducerClient, EventData
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient


KEY_VAULT_NAME  = os.getenv("KEY_VAULT_NAME", "croc-kv-xxxxxx")
SECRET_NAME     = "eventhub-send-conn-str"
EVENTHUB_NAME   = "crocodile-stream"
SEND_INTERVAL_S = 2      # seconds between events; set to 0 for burst testing

AGE_CLASSES = ["Adult", "Subadult", "Juvenile", "Hatchling"]

SEX_VALUES = ["Male", "Female", "Unknown"]

HABITAT_TYPES = [
    "Billabongs",
    "Brackish Rivers",
    "Coastal Lagoons",
    "Coastal Wetlands",
    "Estuaries",
    "Estuarine Systems",
    "Flooded Savannas",
    "Forest Rivers",
    "Forest Swamps",
    "Freshwater Marshes",
    "Freshwater Rivers",
    "Freshwater Wetlands",
    "Gorges",
    "Lagoons",
    "Lakes",
    "Large Rivers",
    "Mangroves",
    "Marshes",
    "Oases",
    "Oxbow Lakes",
    "Ponds",
    "Reservoirs",
    "Rivers",
    "Shaded Forest Rivers",
    "Slow Rivers",
    "Slow Streams",
    "Small Streams",
    "Swamps",
    "Tidal Rivers",
]

AGE_CLASS_BOUNDS = {
    "Adult": {
        "length_min": 0.93,  "length_max": 6.12,
        "weight_min": 8.4,   "weight_max": 1139.7,
    },
    "Hatchling": {
        "length_min": 0.14,  "length_max": 0.82,
        "weight_min": 4.4,   "weight_max": 263.9,
    },
    "Juvenile": {
        "length_min": 0.33,  "length_max": 3.65,
        "weight_min": 4.7,   "weight_max": 498.9,
    },
    "Subadult": {
        "length_min": 0.96,  "length_max": 5.10,
        "weight_min": 9.4,   "weight_max": 827.2,
    },
}

OBS_DATE_START = date(2007, 2, 1)
OBS_DATE_END   = date(2022, 12, 31)
OBS_DATE_RANGE = (OBS_DATE_END - OBS_DATE_START).days


def random_obs_date() -> str:
    offset = random.randint(0, OBS_DATE_RANGE)
    return (OBS_DATE_START + timedelta(days=offset)).strftime("%Y-%m-%d")


def generate_observation() -> dict:
    age_class = random.choice(AGE_CLASSES)
    bounds    = AGE_CLASS_BOUNDS[age_class]

    return {
        "observed_length_m":   round(random.uniform(bounds["length_min"], bounds["length_max"]), 2),
        "observed_weight_kg":  round(random.uniform(bounds["weight_min"], bounds["weight_max"]), 1),
        "age_class":           age_class,
        "sex":                 random.choice(SEX_VALUES),
        "date_of_observation": random_obs_date(),
        "habitat_type":        random.choice(HABITAT_TYPES),
    }


def get_eventhub_conn_str() -> str:
    kv_url = f"https://{KEY_VAULT_NAME}.vault.azure.net"
    cred   = DefaultAzureCredential()
    client = SecretClient(vault_url=kv_url, credential=cred)
    return client.get_secret(SECRET_NAME).value


def main():
    conn_str = get_eventhub_conn_str()

    producer = EventHubProducerClient.from_connection_string(
        conn_str=conn_str,
        eventhub_name=EVENTHUB_NAME,
    )

    print(f"sending rando croc every {SEND_INTERVAL_S}s.\n")
    sent = 0

    with producer:
        while True:
            obs     = generate_observation()
            payload = json.dumps(obs)

            batch = producer.create_batch()
            batch.add(EventData(payload))
            producer.send_batch(batch)

            sent += 1
            print(f"[{sent:>5}]  {obs}")
            time.sleep(SEND_INTERVAL_S)


if __name__ == "__main__":
    main()