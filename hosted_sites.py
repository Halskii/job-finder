"""Employers on Oracle Recruiting Cloud and iCIMS, stored as boards like the Workday ones (retail_oracle.py and retail_sitemap.py hold the
readers; the companies in their own tables are not repeated here).

A stored board is {"name", "host", "site"} for Oracle (system `oraclehcm`; `site` is the site number in the career page's address) and
{"name", "host"} for iCIMS (system `icims`). Both are searched with the Workday search words, and their postings are listed without
text: the full posting is read the first time someone's search selects it."""
from __future__ import annotations

import requests

import retail_oracle
import retail_sitemap
import sources
from sources import Job

SYSTEMS = ("oraclehcm", "icims")
ORACLE_PAGES = 2             # pages of 200 per search word: the best matches come first


def _oracle_key(host: str, site: str, name: str = "") -> str:
    """The key retail_oracle's functions take, for a site that is not in its table."""
    key = f"{host}|{site}"
    retail_oracle.ORACLE_BOARDS[key] = (host, site, name or host.split(".")[0])
    return key


def fetch_oraclehcm(entry: dict, search_terms: list[str], delay: float = 0.4) -> list[Job]:
    key = _oracle_key(entry["host"], entry["site"], entry.get("name", ""))
    jobs = retail_oracle.fetch_oracle(key, search_terms, ORACLE_PAGES, delay)
    for j in jobs:
        j.id = f"oh:{key}:{j.id.rsplit(':', 1)[-1]}"
        j.source = "oraclehcm"
        j.detail = {**j.detail, "host": entry["host"], "site": entry["site"]}
    return jobs


def fill_oraclehcm_detail(job: Job) -> None:
    key = _oracle_key(job.detail["host"], job.detail["site"], job.company)
    retail_oracle.fill_oracle_detail(job, key)


def _icims_site(host: str, name: str = "") -> retail_sitemap.Site:
    return retail_sitemap._icims(name or host.split(".")[0], host, company_from="org")


def fetch_icims(entry: dict, search_terms: list[str], delay: float = 0.4) -> list[Job]:
    site = _icims_site(entry["host"], entry.get("name", ""))
    jobs = retail_sitemap.parse_sitemap(site, retail_sitemap.read_sitemaps(site, delay), search_terms, f"ic:{entry['host']}")
    for j in jobs:
        j.source = "icims"
        j.detail = {**j.detail, "host": entry["host"]}
    return jobs


def fill_icims_detail(job: Job) -> None:
    retail_sitemap.fill_sitemap_detail(job, _icims_site(job.detail["host"], job.company))


def oracle_text(row) -> str:
    """The text of a stored Oracle posting, asked for again by its id. A posting that was taken down answers with an empty list; that is
    raised as the 404 other sites give, which is what liveness.py looks for."""
    host, site = row["id"].split(":", 2)[1].split("|")
    posting = row["id"].split(":", 2)[2]
    key = _oracle_key(host, site)
    url = retail_oracle.detail_url(key, posting)
    if not retail_oracle._get_json(host, url, 0.0).get("items"):
        gone = requests.Response()
        gone.status_code = 404
        raise requests.HTTPError("posting taken down", response=gone)
    job = Job(row["id"], "oraclehcm", row["company"], row["title"], "", row["url"] or "", detail={"api": url, "host": host, "site": site})
    fill_oraclehcm_detail(job)
    return job.description


FETCHERS = {"oraclehcm": fetch_oraclehcm, "icims": fetch_icims}
sources.DETAIL_FILLERS.update({"oraclehcm": fill_oraclehcm_detail, "icims": fill_icims_detail})
