from app.scrapers.base import RawListing, Scraper, ScraperError, SourceBlocked
from app.scrapers.linkedin_email import LinkedInEmailScraper
from app.scrapers.malawi_boards import CareerAdMwScraper, CareersMwScraper
from app.scrapers.new_boards import (
    AllJobspoScraper,
    MvungiScraper,
    OnlineJobMwScraper,
    ProfdirScraper,
    ReliefWebScraper,
    UnjobsScraper,
)
from app.scrapers.wp_job_manager import JobSearchMalawiScraper, NtchitoScraper

ALL_SCRAPERS = (
    JobSearchMalawiScraper,
    NtchitoScraper,
    CareersMwScraper,
    CareerAdMwScraper,
    OnlineJobMwScraper,
    MvungiScraper,
    ProfdirScraper,
    AllJobspoScraper,
    ReliefWebScraper,
    UnjobsScraper,
    LinkedInEmailScraper,
)

__all__ = [
    "ALL_SCRAPERS",
    "CareerAdMwScraper",
    "CareersMwScraper",
    "JobSearchMalawiScraper",
    "LinkedInEmailScraper",
    "NtchitoScraper",
    "RawListing",
    "Scraper",
    "ScraperError",
    "SourceBlocked",
]
