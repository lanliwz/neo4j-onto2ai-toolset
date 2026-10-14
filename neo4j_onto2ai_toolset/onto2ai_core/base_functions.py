import logging
import os
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)
_DEFAULT_ONTO_ROOT = Path(__file__).resolve().parents[2] / "resource" / "ontology"
ONTO_ROOT = os.getenv("ONTOLOGY_ROOT_PATH") or str(_DEFAULT_ONTO_ROOT)


@lru_cache(maxsize=8)
def _read_ontology_catalog(catalog_path: str) -> dict[str, str]:
    path = Path(catalog_path).expanduser().resolve()
    root = ElementTree.parse(path).getroot()
    mappings = {}
    for entry in root.findall(".//{*}uri"):
        name = (entry.get("name") or "").strip()
        target = (entry.get("uri") or "").strip()
        if name and target:
            mappings[name.rstrip("/")] = str((path.parent / target).resolve())
    return mappings


def _catalog_file_path(url: str) -> str | None:
    catalog_path = os.getenv("ONTOLOGY_CATALOG_PATH", "").strip()
    if not catalog_path:
        return None

    mappings = _read_ontology_catalog(catalog_path)
    candidate = url.split("#", 1)[0].rstrip("/")
    while candidate:
        mapped_path = mappings.get(candidate)
        if mapped_path:
            return mapped_path
        if "/" not in candidate:
            break
        candidate = candidate.rsplit("/", 1)[0]
    return None


def resolve_rdf_file_path(url: str, ext: str = ".rdf") -> str:
    """Resolve an ontology URI to its catalog-backed or mirrored local file."""
    return _catalog_file_path(url) or url_to_filepath(url, ext)


def get_rdf_data(url, ext=".rdf", local_only=False):
    file_path = resolve_rdf_file_path(url, ext)
    if not os.path.exists(file_path):
        if local_only:
            raise FileNotFoundError(
                f"Local ontology file not found for {url}: {file_path}"
            )
        download_as_rdf(url)

    try:
        with open(file_path, "r", encoding="utf-8") as file:
            content = file.read()
        return content
    except FileNotFoundError:
        raise FileNotFoundError(f"The file '{file_path}' was not found.")
    except IOError as exc:
        raise OSError(f"An error occurred while reading the file '{file_path}'.") from exc

def url_to_filepath(url, ext=".rdf"):
    parsed_url = urlparse(url)

    # Replace '.' in the domain with '_'
    domain = os.path.join(ONTO_ROOT, parsed_url.netloc.replace(".", "_"))

    # Use the path and filename from the URL as the file path
    path = parsed_url.path.strip('/')
    if path.endswith('/'):
        path = path.rstrip('/')  # Remove the trailing '/'

    # Extract the last part of the path for the filename
    if '/' in path:
        *dirs, filename = path.split('/')
        path = os.path.join(*dirs, filename + ext)
    else:
        filename = path

    # Construct the save path
    save_path = os.path.join(domain, path or filename)

    return save_path

def download_as_rdf(url):
    # Parse the URL
    save_path = url_to_filepath(url)
    os.makedirs(os.path.dirname(save_path), exist_ok=True)

    # Fetch and save the content
    response = requests.get(url, timeout=30)
    response.raise_for_status()  # Ensure we got a successful response
    with open(save_path, 'wb') as file:
        file.write(response.content)
    logger.info(f"Content saved to {save_path}")


# print(get_rdf_data('https://spec.edmcouncil.org/fibo/ontology/master/latest/FND/AgentsAndPeople/Agents/'))
