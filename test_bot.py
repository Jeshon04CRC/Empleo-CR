import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import bot
import sources
from criteria import CR_TZ, entry_experience, publication_time, spanish_job

NOW = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
SPANISH = ("Buscamos una persona para apoyar al equipo de tecnología. "
           "Nos interesa que tengas hasta un año de experiencia en desarrollo de aplicaciones.")
ENGLISH = ("We are looking for a teammate to support our software group. "
           "We welcome candidates with zero to one year of experience in software development.")


def offer(id, *, title="Desarrollador", company="Empresa", description=SPANISH, posted=NOW):
    value = posted.isoformat() if isinstance(posted, datetime) else posted
    return sources.Job(id, id, title, company, "Costa Rica", "https://example.com/job/" + id,
                       value, description=description, observed_at=NOW)


class JobCriteriaTest(unittest.TestCase):
    def test_requirements_in_spanish_and_english(self):
        for requirement in (SPANISH, ENGLISH, "Sin experiencia requerida", "Experiencia: 6–12 meses",
                            "Experiencia mínima de un año", "0–1 años de experiencia"):
            with self.subTest(requirement=requirement):
                self.assertTrue(entry_experience("Developer", requirement))
        for requirement in ("", "Entre uno y dos años de experiencia", "1.5 years of work experience",
                            "Sin experiencia en Python. Experiencia laboral: más de un año",
                            "1 año y 3 meses de experiencia", "Experiencia > 12 meses"):
            with self.subTest(requirement=requirement):
                self.assertFalse(entry_experience("Junior Developer", requirement))

    def test_publication_time(self):
        self.assertEqual(NOW, publication_time("2026-12-10T12:00:00-06:00", NOW))
        self.assertEqual(NOW - timedelta(hours=24), publication_time("Hace 23 horas", NOW))
        self.assertIsNone(publication_time("Hace 6+ horas", NOW))
        self.assertIsNone(publication_time("Actualizada hace 2 horas", NOW))
        self.assertIsNone(publication_time("31/11/2026", NOW))

    def test_spanish_priority_uses_description_and_language_requirements(self):
        self.assertTrue(spanish_job(SPANISH))
        self.assertTrue(spanish_job(SPANISH + " Inglés deseable."))
        self.assertFalse(spanish_job(SPANISH + " Inglés B2 indispensable."))
        self.assertFalse(spanish_job(ENGLISH))

    @patch.object(sources, "load_details")
    def test_filter_and_rank_before_deduplication(self, load_details):
        cfg = yaml.safe_load(bot.CONFIG_PATH.read_text(encoding="utf-8"))
        jobs = [
            offer("en", company="BAC", description=ENGLISH),
            offer("es"),
            offer("translated", description=ENGLISH),
            offer("expired-copy", posted=NOW - timedelta(hours=25)),
            offer("cutoff", title="Analista", posted=NOW - timedelta(hours=24)),
            offer("unknown", title="Agente", posted=""),
            offer("yesterday", title="Técnico", posted="2026-12-09"),
            offer("future", title="Programador", posted=NOW + timedelta(seconds=1)),
            offer("senior", title="Senior Developer Jr", company="BAC"),
            offer("mid", title="Desarrollador II", company="BAC"),
            offer("intern", title="Pasante de TI", company="BAC"),
            offer("over", title="Junior Software Engineer", company="BAC",
                  description="Requires two years of experience."),
        ]
        load_details.return_value = None
        results = bot.select_jobs(bot.apply_filters(jobs, cfg), {}, timedelta(hours=24),
                                 [re.compile("BAC")], now=NOW)
        self.assertEqual(["es", "cutoff", "en"], [job.id for job, _, _ in results])

    @patch.object(sources, "request")
    def test_read_structured_description_and_precise_date(self, request):
        data = {"@graph": [{"@type": "JobPosting", "description": f"<p>{SPANISH}</p>",
                            "datePosted": "2026-12-10T11:25:00-06:00",
                            "experienceRequirements": {"monthsOfExperience": 12}}]}
        request.return_value = SimpleNamespace(headers={}, text=(
            f'<script type="application/ld+json">{json.dumps(data)}</script>'
        ))
        job = offer("structured", description="", posted="")
        sources.load_details(job)
        self.assertEqual(SPANISH, job.description)
        self.assertEqual(NOW - timedelta(minutes=35), publication_time(job.posted, NOW))
        self.assertEqual(12, job.experience_months)

    def test_workflow_hours_in_costa_rica(self):
        workflow = bot.ROOT / ".github/workflows/ofertas.yml"
        parsed = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        minute, hours, *days = parsed["on"]["schedule"][0]["cron"].split()
        local = [NOW.replace(hour=int(hour), minute=int(minute)).astimezone(CR_TZ).time()
                 for hour in hours.split(",")]
        self.assertEqual(["06:00", "12:00", "18:00"], sorted(t.strftime("%H:%M") for t in local))
        self.assertEqual(["*", "*", "*"], days)


if __name__ == "__main__":
    unittest.main()
