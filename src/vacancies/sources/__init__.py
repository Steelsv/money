from src.vacancies.sources.budu import fetch_budu_remote_vacancies
from src.vacancies.sources.habr_career import fetch_habr_remote_vacancies
from src.vacancies.sources.hh_client import fetch_hh_remote_vacancies
from src.vacancies.sources.kadrof import fetch_kadrof_remote_vacancies
from src.vacancies.sources.tg_jobs import fetch_tg_job_channels

__all__ = [
    "fetch_budu_remote_vacancies",
    "fetch_habr_remote_vacancies",
    "fetch_hh_remote_vacancies",
    "fetch_kadrof_remote_vacancies",
    "fetch_tg_job_channels",
]
