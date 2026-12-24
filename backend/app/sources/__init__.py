from app.sources.adp import ADPAdapter
from app.sources.adzuna import AdzunaAdapter
from app.sources.amazon import AmazonAdapter
from app.sources.apple import AppleAdapter
from app.sources.ashby import AshbyAdapter
from app.sources.avature import AvatureAdapter
from app.sources.bamboohr import BambooHRAdapter
from app.sources.base import Adapter, NormalizedJob
from app.sources.breezy import BreezyAdapter
from app.sources.bullhorn import BullhornAdapter
from app.sources.comeet import ComeetAdapter
from app.sources.gusto import GustoAdapter
from app.sources.hiringthing import HiringThingAdapter
from app.sources.teamtailor import TeamtailorAdapter
from app.sources.applicantpro import ApplicantProAdapter
from app.sources.jobscore import JobScoreAdapter
from app.sources.ukg import UKGAdapter
from app.sources.brassring import BrassRingAdapter
from app.sources.peopleadmin import PeopleAdminAdapter
from app.sources.cornerstone import CornerstoneAdapter
from app.sources.pageup import PageUpAdapter
from app.sources.himalayas import HimalayasAdapter
from app.sources.jobicy import JobicyAdapter
from app.sources.nystatejobs import NYStateJobsAdapter
from app.sources.neogov import NeogovAdapter
from app.sources.paycom import PaycomAdapter
from app.sources.taleobe import TaleoBEAdapter
from app.sources.eightfold import EightfoldAdapter
from app.sources.gem import GemAdapter
from app.sources.google import GoogleAdapter
from app.sources.greenhouse import GreenhouseAdapter
from app.sources.hackernews import HackerNewsAdapter
from app.sources.icims import ICIMSAdapter
from app.sources.jazzhr import JazzHRAdapter
from app.sources.jibe import JibeAdapter
from app.sources.jobdiva import JobDivaAdapter
from app.sources.jobvite import JobviteAdapter
from app.sources.jsearch import JSearchAdapter
from app.sources.lever import LeverAdapter
from app.sources.manatal import ManatalAdapter
from app.sources.microsoft import MicrosoftAdapter
from app.sources.oracle_hcm import OracleHCMAdapter
from app.sources.paylocity import PaylocityAdapter
from app.sources.phenom import PhenomAdapter
from app.sources.pinpoint import PinpointAdapter
from app.sources.polymer import PolymerAdapter
from app.sources.radancy import RadancyAdapter
from app.sources.recruitee import RecruiteeAdapter
from app.sources.remoteok import RemoteOKAdapter
from app.sources.remotive import RemotiveAdapter
from app.sources.rippling import RipplingAdapter
from app.sources.simplify import SimplifyAdapter
from app.sources.smartrecruiters import SmartRecruitersAdapter
from app.sources.successfactors import SuccessFactorsAdapter
from app.sources.taleo import TaleoAdapter
from app.sources.themuse import TheMuseAdapter
from app.sources.workable import WorkableAdapter
from app.sources.workable_search import WorkableSearchAdapter
from app.sources.website import WebsiteAdapter
from app.sources.workday import WorkdayAdapter
from app.sources.yc import YCAdapter
from app.sources.zoho import ZohoRecruitAdapter

ADAPTERS: dict[str, Adapter] = {
    a.ats: a
    for a in (
        GreenhouseAdapter(),
        LeverAdapter(),
        AshbyAdapter(),
        WorkdayAdapter(),
        SmartRecruitersAdapter(),
        WorkableAdapter(),
        WorkableSearchAdapter(),
        AmazonAdapter(),
        MicrosoftAdapter(),
        GoogleAdapter(),
        AppleAdapter(),
        OracleHCMAdapter(),
        ICIMSAdapter(),
        EightfoldAdapter(),
        SuccessFactorsAdapter(),
        RipplingAdapter(),
        BambooHRAdapter(),
        RecruiteeAdapter(),
        BreezyAdapter(),
        PinpointAdapter(),
        GemAdapter(),
        PolymerAdapter(),
        JazzHRAdapter(),
        RadancyAdapter(),  # TalentBrew careers sites (Spectrum, Moody's, Arm...), from their sitemaps
        # Phenom careers sites (CVS, O'Reilly, Lowe's, TJX...): most front a Workday board, so they were left out to
        # avoid duplicates until Workday's Cloudflare began refusing our client (2026-11-17); dedupe merges copies.
        PhenomAdapter(),
        AvatureAdapter(),  # Avature portals (Koch, Bloomberg, Synopsys...), from their sitemaps
        TaleoAdapter(),  # Oracle Taleo Enterprise career sections (Textron, D.R. Horton, Zions...)
        ADPAdapter(),  # ADP Workforce Now career centers
        PaylocityAdapter(),  # Paylocity job boards
        JobviteAdapter(),  # jobs.jobvite.com career sites
        # iCIMS Jibe career sites: only those behind an iCIMS portal that lists nothing itself (pipeline/icims_jibe.py);
        # auto_add is off, since most Jibe sites front an iCIMS or Workday board that is already tracked.
        JibeAdapter(),
        ComeetAdapter(),  # Comeet careers widgets (Nimble...), via the public careers API and the page's token
        JobScoreAdapter(),  # careers.jobscore.com boards, one JSON feed each (2026-12-19)
        UKGAdapter(),  # UKG Pro Recruiting (UltiPro) boards; robots.txt disallows the list, read at the user's choice (2026-12-21)
        BrassRingAdapter(),  # Kenexa BrassRing Talent Gateway sites (2026-12-22): 50 jobs with descriptions a request
        CornerstoneAdapter(),  # Cornerstone (csod.com) career sites of universities and colleges, the site's own search API (2026-12-23)
        PageUpAdapter(),  # PageUp career sites (Cal State, Kenyon...), one RSS feed each (2026-12-23)
        PeopleAdminAdapter(),  # universities' PeopleAdmin sites, one Atom feed each; robots.txt disallows, read at the user's choice (2026-12-21)
        HimalayasAdapter(),  # himalayas.app remote jobs open to the US (aggregator; terms allow the public API, credit it) (2026-12-21)
        JobicyAdapter(),  # jobicy.com remote jobs open to the US (aggregator; terms allow storing with credit) (2026-12-21)
        TaleoBEAdapter(),  # Taleo Business Edition (*.tbe.taleo.net): one RSS feed per site (2026-12-24)
        PaycomAdapter(),  # paycomonline.net career portals (2026-12-24)
        NeogovAdapter(),  # governmentjobs.com / schooljobs.com: US public employers' IT jobs (2026-12-24)
        NYStateJobsAdapter(),  # statejobs.ny.gov: every NY State agency's vacancies in one table (2026-12-22)
        GustoAdapter(),  # jobs.gusto.com: small US employers hiring through Gusto (2026-12-19)
        TeamtailorAdapter(),  # {company}.teamtailor.com career sites, one RSS feed each (2026-12-20)
        ApplicantProAdapter(),  # {sub}.applicantpro.com and {sub}.isolvedhire.com (isolved Talent Acquisition) sites, one JSON list each (2026-12-20)
        HiringThingAdapter(),  # HiringThing and its white-label brands: ~2,700 small US employers (2026-12-20)
        # Staffing and IT-consulting ATSs (much of LinkedIn's IT volume): the employer shown is the firm.
        JobDivaAdapter(),
        BullhornAdapter(),
        ZohoRecruitAdapter(),
        ManatalAdapter(),
        SimplifyAdapter(),
        YCAdapter(),
        HackerNewsAdapter(),
        WebsiteAdapter(),
        TheMuseAdapter(),
        RemotiveAdapter(),
        RemoteOKAdapter(),
        AdzunaAdapter(),
        JSearchAdapter(),
    )
}

__all__ = ["ADAPTERS", "Adapter", "NormalizedJob", "auto_addable"]


def auto_addable(ats: str) -> bool:
    """Whether harvesting, discovery and imported lists may add a board of this platform on their own."""
    a = ADAPTERS.get(ats)
    return bool(a) and not a.aggregator and a.auto_add
