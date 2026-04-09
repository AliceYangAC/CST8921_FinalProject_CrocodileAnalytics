import json
import os
import csv
from pathlib import Path
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.keyvault.secrets import SecretClient
from openai import AzureOpenAI

FOUNDRY_ENDPOINT     = os.getenv("FOUNDRY_ENDPOINT", "")
DEPLOYMENT_NAME      = "gpt-4.1-mini"
API_VERSION          = "2025-04-01-preview"
KEY_VAULT_NAME       = os.getenv("KEY_VAULT_NAME", "")

# =============================================================================
# REFERENCE LOOKUP — built once from crocodile_dataset.csv
#
# Lookup key: (habitat_type, age_class)
#   → {"species": set of scientific names, "countries": set of country/region strings}
#
# Species index: scientific_name → {common_name, family, genus, conservation_status}
# =============================================================================

def _load_reference(csv_path: str = "crocodile_dataset.csv") -> tuple[dict, dict]:
    """
    Returns:
        lookup  : dict[(habitat_type, age_class)] = {"species": set, "countries": set}
        species : dict[scientific_name] = {common_name, family, genus, conservation_status}
    """
    lookup: dict[tuple, dict] = {}
    species: dict[str, dict] = {}

    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Reference dataset not found at '{csv_path}'. "
            "Upload crocodile_dataset.csv to the same directory as this script."
        )

    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sci     = row["Scientific Name"].strip()
            country = row["Country/Region"].strip()
            habitat = row["Habitat Type"].strip()
            age     = row["Age Class"].strip()

            key = (habitat, age)
            if key not in lookup:
                lookup[key] = {"species": set(), "countries": set()}
            lookup[key]["species"].add(sci)
            lookup[key]["countries"].add(country)

            if sci not in species:
                species[sci] = {
                    "common_name":         row["Common Name"].strip(),
                    "scientific_name":     sci,
                    "family":              row["Family"].strip(),
                    "genus":               row["Genus"].strip(),
                    "conservation_status": row["Conservation Status"].strip(),
                }

    return lookup, species


_LOOKUP: dict | None = None
_SPECIES: dict | None = None


def _get_reference() -> tuple[dict, dict]:
    global _LOOKUP, _SPECIES
    if _LOOKUP is None:
        _LOOKUP, _SPECIES = _load_reference()
    return _LOOKUP, _SPECIES


def get_dataset_candidates(obs: dict) -> dict:
    """
    Returns a dict with:
        species   : list of species metadata dicts matching (habitat_type, age_class)
        countries : sorted list of country strings matching the same key
    Returns empty lists if the combination has never appeared in the dataset.
    """
    lookup, species_meta = _get_reference()
    key = (obs.get("habitat_type", ""), obs.get("age_class", ""))
    entry = lookup.get(key, {})

    matched_species   = [species_meta[n] for n in entry.get("species", set()) if n in species_meta]
    matched_countries = sorted(entry.get("countries", set()))

    return {"species": matched_species, "countries": matched_countries}


# =============================================================================
# KEY VAULT / FOUNDRY CLIENT
# =============================================================================

def _get_kv_secret(secret_name: str) -> str:
    kv_url = f"https://{KEY_VAULT_NAME}.vault.azure.net"
    cred   = DefaultAzureCredential()
    client = SecretClient(vault_url=kv_url, credential=cred)
    return client.get_secret(secret_name).value


def build_foundry_client() -> AzureOpenAI:
    endpoint = FOUNDRY_ENDPOINT

    if not endpoint and KEY_VAULT_NAME:
        endpoint = _get_kv_secret("foundry-endpoint")

    if not endpoint:
        raise ValueError(
            "No Foundry endpoint found. Set FOUNDRY_ENDPOINT env var "
            "or KEY_VAULT_NAME pointing to a vault with 'foundry-endpoint' secret."
        )

    api_key = os.getenv("FOUNDRY_API_KEY", "")
    if not api_key:
        try:
            token_provider = get_bearer_token_provider(
                DefaultAzureCredential(),
                "https://cognitiveservices.azure.com/.default"
            )
            return AzureOpenAI(
                azure_endpoint=endpoint,
                azure_ad_token_provider=token_provider,
                api_version=API_VERSION,
            )
        except Exception:
            pass

    if not api_key and KEY_VAULT_NAME:
        api_key = _get_kv_secret("foundry-api-key")

    if not api_key:
        raise ValueError(
            "No API key found. Set FOUNDRY_API_KEY env var, "
            "or ensure Managed Identity / Key Vault is configured."
        )

    return AzureOpenAI(
        azure_endpoint=endpoint,
        api_key=api_key,
        api_version=API_VERSION,
    )


_client: AzureOpenAI | None = None


def _get_client() -> AzureOpenAI:
    global _client
    if _client is None:
        _client = build_foundry_client()
    return _client


# =============================================================================
# CLASSIFICATION
#
# Inputs (from simulator):  habitat_type, age_class, sex, length, weight, date
# Predicted by GPT:         common_name, scientific_name, family, genus,
#                           conservation_status, confidence, reasoning,
#                           predicted_country  ← new
#
# Validated against dataset:
#   species_validated  — GPT's scientific_name is in the dataset candidate set
#   country_validated  — GPT's predicted_country is in the dataset candidate set
# =============================================================================

def classify_crocodile(obs: dict) -> dict:
    """
    Classifies a single observation using gpt-4.1-mini, grounded with
    candidate species and candidate countries drawn from crocodile_dataset.csv
    for the same (habitat_type, age_class) combination.

    The simulator no longer emits country_region. GPT predicts it.

    Returns the GPT classification dict plus validation fields:
        candidate_species    list[str]   scientific names from dataset for this habitat/age
        candidate_countries  list[str]   countries from dataset for this habitat/age
        species_validated    bool|None   GPT's scientific_name in candidate_species
        country_validated    bool|None   GPT's predicted_country in candidate_countries
        validation_note      str
    """
    candidates = get_dataset_candidates(obs)
    candidate_species_names   = [c["scientific_name"] for c in candidates["species"]]
    candidate_countries       = candidates["countries"]

    if candidates["species"]:
        species_block = "\n".join(
            f"  - {c['scientific_name']} ({c['common_name']}) — {c['conservation_status']}"
            for c in candidates["species"]
        )
        country_block = ", ".join(candidate_countries) if candidate_countries else "unknown"

        candidate_guidance = (
            f"\nThe reference dataset records the following for "
            f"{obs.get('habitat_type')} / {obs.get('age_class')}:\n"
            f"Known species:\n{species_block}\n"
            f"Known countries: {country_block}\n\n"
            "Prefer a species and country from these lists if the measurements are consistent. "
            "You may deviate only if measurements strongly exclude all listed options."
        )
    else:
        candidate_guidance = (
            "\nNo prior observations in the reference dataset match this habitat/age combination. "
            "Use your taxonomic knowledge alone."
        )

    prompt = f"""
You are a wildlife biologist and crocodilian taxonomy expert.
Based on the field observation below, identify the most likely crocodilian species
AND predict the most likely country or region where this individual was observed.
{candidate_guidance}

Observation:
  - Observed Length : {obs.get('observed_length_m')} m
  - Observed Weight : {obs.get('observed_weight_kg')} kg
  - Age Class       : {obs.get('age_class')}
  - Sex             : {obs.get('sex')}
  - Habitat Type    : {obs.get('habitat_type')}
  - Date            : {obs.get('date_of_observation')}

Return ONLY a JSON object with exactly these keys — no markdown, no preamble:
{{
  "common_name":        "<species common name>",
  "scientific_name":    "<Genus species>",
  "family":             "<taxonomic family>",
  "genus":              "<genus>",
  "conservation_status":"<IUCN status>",
  "predicted_country":  "<most likely country or region>",
  "confidence":         <integer 0-100>,
  "reasoning":          "<one sentence explaining the key discriminating factors>"
}}
"""

    response = _get_client().chat.completions.create(
        model=DEPLOYMENT_NAME,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.2,
        max_tokens=300,
    )

    raw = response.choices[0].message.content.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    result = json.loads(raw)

    # --- Validation against dataset ---
    gpt_species = result.get("scientific_name", "")
    gpt_country = result.get("predicted_country", "")

    species_validated = (gpt_species in candidate_species_names) if candidate_species_names else None
    country_validated = (gpt_country in candidate_countries)     if candidate_countries     else None

    notes = []
    if species_validated is True:
        notes.append(f"Species '{gpt_species}' confirmed in dataset for this habitat/age.")
    elif species_validated is False:
        notes.append(
            f"Species '{gpt_species}' NOT in dataset candidates "
            f"({', '.join(candidate_species_names)})."
        )
    else:
        notes.append("No species reference data for this habitat/age combination.")

    if country_validated is True:
        notes.append(f"Country '{gpt_country}' confirmed in dataset for this habitat/age.")
    elif country_validated is False:
        notes.append(
            f"Country '{gpt_country}' NOT in dataset candidates "
            f"({', '.join(candidate_countries)})."
        )
    else:
        notes.append("No country reference data for this habitat/age combination.")

    result["candidate_species"]   = candidate_species_names
    result["candidate_countries"] = candidate_countries
    result["species_validated"]   = species_validated
    result["country_validated"]   = country_validated
    result["validation_note"]     = " | ".join(notes)

    return result


# =============================================================================
# BATCH HELPER
# =============================================================================

def classify_batch(observations: list[dict]) -> list[dict]:
    results = []
    for i, obs in enumerate(observations):
        try:
            classification = classify_crocodile(obs)
            results.append({**obs, **classification})
        except Exception as exc:
            results.append({**obs, "error": str(exc)})
            print(f"[WARN] observation {i} failed: {exc}")
    return results


# =============================================================================
# QUICK TEST
# =============================================================================

if __name__ == "__main__":
    test_obs = {
        "observed_length_m":   4.2,
        "observed_weight_kg":  310.5,
        "age_class":           "Adult",
        "sex":                 "Male",
        "habitat_type":        "Estuarine Systems",
        "date_of_observation": "2021-06-15",
    }

    print("Connecting to Azure AI Foundry (gpt-4.1-mini)...")
    result = classify_crocodile(test_obs)

    print("\nObservation (no country — simulator does not emit it):")
    for k, v in test_obs.items():
        print(f"  {k}: {v}")

    print("\nClassification + Predictions + Validation:")
    for k, v in result.items():
        print(f"  {k}: {v}")