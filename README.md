# FreshJobs

**Apply first. Get seen first.** A job portal for international students in the US looking for tech work. It finds new IT roles minutes after employers post them, and shows the visa facts that decide whether a job is worth applying to.

**Live:** [freshjobs-prathu.duckdns.org](https://freshjobs-prathu.duckdns.org) (private, for people I've invited)

---

## The problem

International students searching for work in the US lose on three fronts:

- **Timing.** LinkedIn and the big boards often show a posting hours after the employer published it. By then a role can have hundreds of applicants.
- **Noise.** The same job appears again and again: reposted, copied to other sites, re-listed as new, or already closed.
- **Sponsorship.** Whether an employer will hire someone on OPT or sponsor an H-1B is buried in the description, if it's there at all.

## What FreshJobs does

FreshJobs reads employers' own hiring systems directly, every few minutes, and turns what it finds into one clean, searchable feed of tech jobs.

| | |
|---|---|
| **~47,000 job sources** | Company career boards on 30+ hiring platforms (Greenhouse, Lever, Ashby, Workday, iCIMS, SmartRecruiters, Oracle, SuccessFactors, Taleo, Phenom, ADP, Paylocity, JazzHR and more), the Amazon, Microsoft, Google and Apple career sites, Y Combinator startups, Hacker News "Who is hiring?", and curated new-grad lists |
| **2.3 million open US jobs** | Re-checked continuously; about 27,000 new ones a day |
| **Every 5 minutes** | How often the busiest boards are checked |
| **60,000 employers** | With their H-1B sponsorship record attached to every job |

### Fresh

- Every job shows when the employer **posted** it and when FreshJobs **found** it. A "posted in the last hour" filter sits one click away.
- **Email alerts and phone notifications** for your roles, as they come in, hourly or daily. FreshJobs installs on a phone like an app.
- The source list **grows by itself**: links found in multi-company listings reveal employers' own boards, and discovery jobs look for the career boards of companies that sponsor visas or use E-Verify. Every new board is checked for US tech jobs before it's added.

### Clean

- **Tech jobs only.** Every title is classified as clearly IT, possibly IT, or not IT. Only the last group is hidden, and it can be shown with one switch. Borderline titles get a second look from an AI model, with rules that never let it hide a real tech role.
- **Reposts, duplicates and re-listed old jobs** are recognised and hidden by default. The same job copied from a list site to the employer's own board shows once, with the employer's direct apply link.
- **Expired jobs** close once they leave the employer's board, and apply pages are re-checked so dead links drop out.
- **US only:** every location is parsed down to city, state and country, so "Madrid, MD, Spain" or "Hyderabad, IN" never pass as Maryland or Indiana.
- **Possible scams, MLM recruiting and mass-posted ads** (the same ad copied to dozens of cities) carry a warning badge.
- Consultancies and staffing agencies are labelled, so you know whether the job is with the company itself.
- **Remove from my feed** hides a job or a whole employer, and the feed learns from the reasons you give (a state you don't want, senior roles, a title that isn't for you), but only after you agree.

### Visa intelligence

- **H-1B history** for every employer from US Department of Labor filings: how many, for which roles, at what salary and wage level, in which cities.
- **USCIS approvals and denials** per year, including petitions for people new to H-1B.
- **E-Verify** enrolment, which STEM OPT employment requires.
- **What the posting says:** "no sponsorship", "US citizens only", export-control and clearance requirements, "OPT/CPT welcome" or "we sponsor visas". Each is read from the description by rules, with an AI reader for wordings the rules don't settle, and shown as a badge with the sentence that decided it.
- A single verdict per job: **likely sponsor**, **may sponsor**, or **rules it out**. Jobs that rule sponsorship out stay visible, clearly marked, because some employers can still be persuaded.
- **Cap-exempt employers** (universities and research institutes, which don't go through the H-1B lottery) and the lottery weight of the role's usual wage level.

### Personal

- **Resume match:** upload a resume and every job gets a 0–100 score with the reasons: skills matched and missing, experience, education and role fit.
- **Ask in plain English:** "remote data engineer jobs in Texas that sponsor, posted today" becomes the right filters.
- **Search any role** with related roles included ("data engineer" also finds data-platform roles), plus filters for location, experience level, remote, date posted, pay and sponsorship.
- **Pay** as the posting states it, compared with what the same employer offered on its H-1B filings for the role.
- **Company report:** layoff notices from state WARN filings, H-1B and E-Verify history, red flags and good signs, and questions worth asking the recruiter, each fact linked to its source.
- **Application tracker** from saved to offer, with follow-up reminders.

### Help applying

- **ATS resume check:** shows how an applicant tracking system will read your resume file (columns, tables, text that runs together, missing sections) and rebuilds it as a clean one-column Word or PDF file, then reads it back to prove nothing was lost.
- **Tailoring for a job:** rewords your resume in the posting's language. Every edit is checked against your original so it can't invent skills, numbers, titles or credit, and you approve each one.
- **Apply today:** a short daily list of strong, recent matches, each prepared with a tailored resume and draft answers, and a browser extension that fills the application form for you to review and submit.
- **Reach out:** who to contact (alumni, former colleagues, the hiring manager, recruiters), people posting about the job, and honest drafts of a cold email, a LinkedIn note and a referral request.

## How it works

```mermaid
flowchart LR
    subgraph Sources
        A[Employer career boards<br/>30+ hiring platforms]
        B[Big-tech career sites]
        C[Startup and new-grad lists]
    end
    subgraph Collection
        F[Fast and HR lanes<br/>every 5 min]
        S[Slow and Workday lanes<br/>one request per job]
        K[Bulk lane<br/>rate-limited platforms]
        D[Discovery<br/>finds new boards hourly]
    end
    subgraph Processing
        N[Normalize<br/>title, place, pay, experience]
        R[Repost, duplicate<br/>and expiry detection]
        V[Visa signals<br/>H-1B, USCIS, E-Verify]
        M[Resume match<br/>local embeddings]
    end
    A --> F
    B --> S
    C --> K
    D --> A
    F & S & K --> N --> R --> V --> DB[(Jobs database)]
    DB --> M
    DB --> API[REST API] --> UI[Web app and phone app]
    DB --> E[Email and push alerts]
    H[Health monitor<br/>every 15 min] -.checks.-> API
    H -.checks.-> DB
    U[Outside uptime check<br/>every 15 min] -.checks.-> API
```

- **Polling lanes in separate worker processes**, so a slow site never holds up a fast one. Each platform has its own connection pool and request pacing that slows down when a site asks it to, honouring rate limits and `Retry-After`. Busy boards are checked more often than quiet ones.
- **Incremental by design:** only new jobs are fetched in full; known jobs are reconciled from an index without reading their descriptions.
- **Search** over two million jobs usually answers in under a second, using full-text title matching and sort-ordered indexes. Each person's first page is prepared ahead after every update, so it opens quickly.
- **Resume matching runs on the server itself** with a small open-source embedding model. The AI writing tools send resume text to an AI service only when you ask for them.

## Reliability

- **Health monitor** every 15 minutes: the site, every polling worker, each platform's freshness, new-job volume against past weeks, page speed, disk, backups and the AI budget. It also reads the newest jobs the way a person would, looking for places abroad, duplicates, junk titles, floods from one employer and implausible salaries, and emails the admin when something is wrong, once per problem.
- **Self-repair:** a stuck or frozen worker is restarted automatically; boards that move, copy each other or never work are found and switched off by rule each night.
- **Outside uptime check** from GitHub Actions every 15 minutes, which still reports if the whole server is down.
- **Backups:** nightly database backups on the server, a copy in Cloud Storage, and a weekly copy on a separate computer. Restoring a backup has been tested.
- **Safe deploys:** only changed files are sent, and only the parts of the system they affect are restarted.

## Tech stack

| Layer | Built with |
|---|---|
| Backend | Python, FastAPI, SQLAlchemy, httpx (async) |
| Data | SQLite (WAL, FTS5 full-text search, covering indexes) |
| Matching | fastembed (BAAI bge-small) embeddings, rule-based skill and experience extraction |
| AI | Open models on Groq's free tier, with strict JSON schemas and rule checks on every answer |
| Frontend | React, TypeScript, TanStack Query, Tailwind CSS, Vite; installable web app with push notifications |
| Extension | Chrome / Edge (Manifest V3) |
| Hosting | Google Cloud VM, Caddy (HTTPS), systemd, Cloud Storage |
| Quality | 1,400+ automated tests, including every API route with worst-case inputs; a live end-to-end portal check; the health monitor above |

## Collected responsibly

- Only public job listings that employers publish for applicants, through the same public endpoints their own career pages use.
- `robots.txt` and each site's terms are respected. Bot protection, CAPTCHAs and login walls are never bypassed.
- LinkedIn, Indeed, Glassdoor and Meta are never scraped. Postings that exist only there arrive through Google's job search API.
- The browser extension never submits a form on its own unless you switch on its trial mode, and it stops at any human check. Visa questions are answered only from answers you saved.
- Accounts, resumes and alert settings are private to each user.

## Data and credits

- H-1B data: [US Department of Labor, LCA disclosure data](https://www.dol.gov/agencies/eta/foreign-labor/performance).
- Approvals: [USCIS H-1B Employer Data Hub](https://www.uscis.gov/tools/reports-and-studies/h-1b-employer-data-hub).
- E-Verify: [E-Verify Employer Search](https://www.e-verify.gov/e-verify-employer-search).
- Layoff notices: the states' own WARN Act notice lists.
- New-grad and internship lists: [SimplifyJobs](https://github.com/SimplifyJobs) and speedyapply.
- Job-board lists: zshah101 (MIT), Riley-Dorrington/job-board-aggregator (MIT), veresk06/open-ats-feed (MIT), and the [StoreSignal ATS job boards directory](https://github.com/storesignalhq/ats-job-boards) (CC BY 4.0).
- Company discovery: [Common Crawl](https://commoncrawl.org), SBIR.gov awards, and the CNCF, LF AI & Data and CD Foundation landscapes (Apache 2.0).
- Startups: Y Combinator's Work at a Startup, via yc-oss.
- Job search API: [JSearch](https://rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch).

---

© 2026 Prathush Pillai. All rights reserved. The source is published so the work can be seen; it isn't licensed for reuse or redistribution. FreshJobs is private; access is by invitation.
