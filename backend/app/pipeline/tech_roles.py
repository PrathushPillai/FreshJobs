"""Is a job an IT / tech role? From its title alone, into three groups (2026-11-19).

FreshJobs is an IT job feed (the user's decision, 2026-11-19): software, data, AI/ML, cloud and infrastructure,
security, IT support and the like, at any employer (a software engineer at a retailer's head office counts).

- "tech": clearly an IT role ("Senior Software Engineer", "Data Analyst", "IT Support Specialist").
- "edge": could be IT, or tech-adjacent: kept. Plain "Engineer" / "Senior Engineer" / "Analyst" / "Technical Lead"
  (software at a startup, something else at a manufacturer), product and project managers, business analysts, UX/UI,
  solutions and systems engineers, electrical and hardware engineers.
- "other": clearly not IT (store, field, clinical, trades, finance...): the only group that may be dropped.

The rule is lopsided on purpose: dropping a real IT job is worse than keeping a stray one (the user, 2026-11-19:
"please don't leave out real IT jobs"). So a title is "other" only when nothing in it suggests IT, or when the
IT-looking word is qualified away: "Mechanical Engineer", "Financial Analyst", "Security Officer", "Data Entry Clerk",
"CT Technologist". The first draft missed "Forward Deployed Engineer", "Member of Technical Staff", "Founding
Engineer", "Data Center Technician" and "USA_Developer" (an underscore defeated \\w boundaries), found by listing
the commonest "other" titles with tech-ish words.

Word boundaries are letters and digits only, (?<![a-z0-9]) / (?![a-z0-9]), so "_" and "-" separate words; never \\b
(tests/test_source_files.py: a \\b written through a shell became a backspace byte once).
"""

import re


def _words(*patterns: str) -> re.Pattern:
    return re.compile("|".join(f"(?<![a-z0-9])(?:{p})(?![a-z0-9])" for p in patterns), re.I)


# IT titles that contain a word _NOT_TECH would otherwise catch ("Information System Security Officer"): checked
# before it.
# Not IT whatever IT word follows: a business title before an Amazon team name ("Finance Manager, AWS
# Infrastructure"), a medical-records coder, a creative agency's "Forward Deployed" designers (2026-12-20 checkup).
# Checked before _TECH_FIRST.
_PLACEHOLDER = _words(
    # Not a job at all: talent-community sign-ups, general applications, ATS templates and test postings (their
    # placeholder pay, "$1/hr" or "$17-$500,000", showed in the feed; 2026-12-20 pay re-check).
    r"talent (?:community|network|pool)", r"future opportunit\w*", r"general (?:application|interest)",
    r"(?:primary )?template(?=\s*(?:\(|$))", r"test (?:job|posting|requisition)", r"create your own",
    r"employee referrals?", r"expression of interest",
)
_NOT_TECH_FIRST = _words(
    r"recruit(?:er|ers|ing (?:coordinator|partner|manager|specialist|lead))", r"talent (?:acquisition|specialist|partner)",
    r"(?:mra|risk adjustment|medical|hcc|inpatient|outpatient|profee) coders?", r"forward deployed creatives?",
    # 2026-12-23 feed audit: lawyers whatever field they cover ("Senior Cybersecurity Counsel", "AI Counsel")
    r"(?:general |deputy general |associate general |senior |sr\.? |product |privacy |commercial |corporate )?counsel",
    r"attorneys?", r"lawyers?", r"paralegals?",
    # 2026-12-23, university sites: office and fundraising titles naming an IT-looking program ("Executive
    # Assistant-Analytics, Strategy, and Research", "Development Director for Talbot Embedded" (a seminary's
    # embedded program), "Coordinator, Programming and Marketing")
    r"executive assistants?", r"(?<!sw )(?<!software )(?<!product )(?<!application )development director(?=\s*(?:for |of |,|$))", r"programming and marketing",
    r"administrative coordinator",
    r"^(?:(?:sr\.?|senior|principal|lead|staff)\s+)?(?:finance|financial|procurement|energy procurement|sourcing|tax|"
    r"accounting|treasury|payroll|legal|recruiting|marketing|brand|events?|real estate) "
    r"(?:manager|director|analyst|lead|partner|specialist|associate)(?=\s*(?:[,:\-–|(]|$))")

# Never rescued by a description either: medical coders, teaching posts and student jobs name the tools they use.
_NEVER_RESCUED = _words(
    r"(?:mra|risk adjustment|medical|hcc|inpatient|outpatient|profee) coders?",
    # 2026-12-26 crawl batch: a clinic's "HIM Coder II", "Dental Coder", "Claims Compliance Specialty Coder", and
    # a college's student "Computer Lab Assistant"
    r"(?:him|dental|specialty|claims|compliance|surgical|anesthesia|denials?|pro[- ]?fee) coders?",
    r"computer lab (?:assistant|aide|monitor|attendant)s?",
    # 2026-12-21, university job sites (PeopleAdmin): teaching posts and student work-study jobs are not IT jobs
    # for a job seeker, whatever subject they name ("Adjunct Faculty, Cybersecurity", "NFWS - OIT Service Desk").
    r"(?:assistant |associate |visiting |clinical |research )?professors?(?: of practice)?", r"adjunct",
    r"faculty(?! (?:systems?|it|technology|technologies|support|computing|services|affairs systems))", r"lecturers?", r"n?fws", r"work[- ]?study",
    # on-campus jobs for the university's own students; "Student Researcher" or "Student ... Engineer" roles
    # open to any student stay (the dry run of 2026-12-21 would have hidden them)
    r"student (?:assistant|worker|employee|tech|technician|help|desktop|classroom|lab|staff)s?",
    r"federal work[- ]study", r"(?:undergraduate|graduate) student (?:staff|assistant|worker|employee)s?",
    # 2026-12-23, Cornerstone and PageUp university sites: more teaching posts ("Instructor in Information
    # Technology", "Clinical Instructor, Computer Aided Design Drafting", "TPT - Computer Science", "Tutor Module 5:
    # Information Technology", endowed chairs, "Open Rank ... Bioinformatics") and captioners
    r"(?:clinical )?instructor (?:in|of)", r"^(?:clinical )?instructor\s*[,:\-–]", r"clinical instructor",
    r"^tpt", r"(?<!ai )tutors?", r"(?<!machine )(?<!deep )(?<!reinforcement )learning specialist", r"endowed (?:chair|professorship)", r"^open rank", r"(?<=-)\s*open rank(?=\s*-)", r"tenure[- ](?:line|track)",
    r"computer[- ]aided transcriber", r"cart (?:captioner|transcriber|provider)",
    # Cal State campus sites (PageUp): student teaching and grading jobs, deans
    r"teaching associates?", r"graduate (?:teaching )?assistants?", r"(?<!motor )graders?", r"rsca", r"instructional student assistants?",
    r"^dean\s*[,\-–]", r"dean (?:of|for)")

_TECH_FIRST = _words(r"e-?discovery", r"litigation support",
                     # 2026-12-20 checkup: IT titles the rules hid.
                     r"(?:silicon|system|post[- ]silicon|soc) validation", r"enterprise network", r"network manager",
                     r"(?:ia|information assurance|digital|cyber ?space|cyber)\s*/?\s*(?:security )?(?:specialist|planner|operator|analyst)",
                     r"(?:windows |linux |unix )?server administrator",
                     r"(?:jira|confluence|datadog|qualys|splunk|okta|entra(?: id)?|intune|jamf|sccm|tanium|crowdstrike) (?:administrator|admin|specialist|engineer)",
                     r"entra id", r"performance tester", r"(?:qa|test|qa/test) manager",
                     r"technology risk", r"(?:iaas|paas|saas) engineer", r"cyberspace",
                     r"production engineer,?\s*-?\s*(?:iaas|paas|saas|infrastructure|platform|sre)",
                     r"(?:principal|senior|sr\.?|staff|lead) tpm", r"tpm,? (?:ai|ml|infrastructure|platform|software|cloud)",
                     r"is technician", r"systems administration", r"clinical systems engineer",
                     # 2026-12-17, IT titles kept only by their descriptions (read by hand)
                     r"red team", r"server technician", r"end user computing", r"mobile device (?:support|management)",
                     r"application development", r"cryptograph\w*", r"aiml", r"distinguished technologist",
                     r"oracle (?:oic|vbcs|fusion|integration cloud|apex)", r"manual (?:quality|qa|test\w*)",
                     r"identity (?:services|and access|access management|management)",  # "eDiscovery Litigation Technologist" is legal IT
                     r"information (?:systems? )?security", r"isso", r"issm", r"chief information security officer",
                     r"ciso", r"informatic\w*",  # "Nurse Informaticist", "Clinical Informatics Specialist"
                     # 2026-12-13, IT jobs an AI second opinion found labelled "other" (read by hand): "IT Security
                     # Specialist" hit the security-guard rule; desk-side and server support; Amazon data-center ops.
                     r"(?:it|cyber|cloud|application|network|sap|endpoint|data) security", r"deskside",
                     r"desktop (?:technician|support|engineer)", r"pc (?:technician|support)", r"server support",
                     r"infraops",
                     # 2026-12-14, found among titles hidden after the relabel: "network" alone isn't IT (health
                     # plans' provider networks), but these are; "technologist" (medical) and "revenue operations"
                     # (sales) rules hid IT titles that carry them.
                     r"network (?:admin\w*|engineer\w*|architect|security)", r"(?:java|software|cloud|data|it) technologist",
                     r"data (?:analyst|engineer|scientist)", r"(?:ai|automation|software|data) (?:&|and) automation engineer",
                     r"automation engineer")

# Could be IT, and a word in _NOT_TECH or _NON_IT_KIND would otherwise drop it: kept as "edge", checked right after.
_EDGE_FIRST = _words(r"operations research", r"production support", r"hardware technician", r"lms administrator",
                     r"configuration management", r"systems engineering",
                     r"network (?:field |equipment |support |deploy(?:ment)? |install(?:ation)? )?(?:technician|operator|deployment|implementation|tower)",
                     # 2026-12-19: kept only by descriptions until a title-only relabel hid them.
                     r"hardware (?:lab )?technician", r"infra ?delivery(?: install)? technician",
                     r"network and security", r"network equipment", r"creative technologist",
                     r"engineering technologist", r"web accessibility", r"director,? web")

# Look tech, aren't: checked next.
_NOT_TECH = _words(
    # 2026-12-24, isolved sites: machine and building-controls programmers, care and broadcast "programming",
    # a partial-hospitalization (PHP) counselor, home-health OASIS coders, behavioral health support staff, K-12
    # teachers, low-voltage trades, warranty desks, sales "hunters".
    r"(?:plasma table|press brake|cam|alphacam|cabinet vision|bas|fire alarm(?: systems?)?|cad/) ?programm(?:er|ing)",
    r"(?:day|meal|content distribution|broadcast)\b[^,]{0,20}programming", r"php (?:counselor|therapist|clinician)",
    r"building automation", r"partial hospitalization", r"oasis coder", r"behavioral health (?:tech\w*|specialist|counselor|worker|aide)",
    r"(?:support|family integration) specialist \(?(?:css\)?\s*)?[-–]?\s*behavioral", r"family integration specialist",
    r"(?:computer science|cs|stem|coding) teacher",
    r"api (?:manufacturing|production|plant|synthesis|process chemist\w*)(?! (?:systems?|software|it|data|automation))", r"(?:line|prep|sous|head|lead|short order|pastry|breakfast) cooks?",
    # 2026-12-24, PageUp university feeds: a campus named "Ozarks Tech Campus" is no tech job; nor is an art model
    r"tech campus", r"life drawing", r"(?:art|figure) models?",
    # 2026-12-27, Paycom portals from Common Crawl: data-center cleaning crews, industrial radiographers and API
    # (petroleum) inspectors, casino slot techs, school teachers, activity programming, community-support and
    # residential staff, a cardiac billing coder.
    r"data cent(?:er|re) cleaning", r"radiographers?", r"api (?:inspector|510|570|653)\w*", r"slot tech\w*",
    r"teachers?", r"(?:enrichment|adaptive) programming", r"community support specialist", r"residential technician",
    r"cardiac coder", r"profee",
    r"\bnc programm\w*", r"cam nc",
    r"(?<!it )(?<!it / )low voltage tech\w*", r"warranty", r"\(hunter\s*\+\s*closer\)",
    # 2026-12-20 checkup: apparel and plumbing designers, food safety, fire-alarm and fuel systems trades, a
    # phlebotomist, marine-mammal care, an I&E (instrumentation & electrical) designer, store design studios.
    r"designer\s*[\[(]?\s*(?:dresses|swim\w*|knits?|wovens?|denim|footwear|apparel|handbags?|accessories|sleepwear|outerwear|menswear|womenswear|kids)",
    r"(?:dresses|swim\w*|knits?|wovens?|denim|footwear|apparel|handbags?|accessories|sleepwear|outerwear|menswear|womenswear) designer",
    r"plumbing designer", r"food (?:systems? )?(?:&\s*|and )?safety", r"fire (?:alarm |sprinkler |protection )?systems? (?:technician|tech|inspector|installer)",
    # 2026-12-20, the first live AI feed audit: hospital ED and central-support techs, lab and environmental analysts
    # and scientists, a collision-repair estimator, procurement engineers, lead generation.
    r"(?:ed|er|emergency department|central (?:support|supply|sterile)|mental health|behavioral health) techs?",
    r"(?:lab|laboratory|asbestos|materials|chemistry|chemical|environmental|spectroscopy|microbiology|qc) (?:analysts?|scientists?)",
    r"(?:organic|inorganic|analytical) (?:spectroscopy|chemistry)", r"environmental (?:staff )?scientists?",
    r"estimators?", r"procurement engineers?", r"lead generation", r"funeral", r"(?<!systems )(?<!digital )(?<!technical )librarians?",
    r"(?:customer service|ev|electric vehicle|production|construction|facilities|quality|qa|qc|manufacturing|assembly) technicians?",
    r"warehouse (?:associates?|workers?|operators?|leads?|supervisors?|managers?|clerks?|pickers?|packers?|handlers?|team members?|coordinators?)",
    r"phlebotom\w*", r"marine mammal", r"fuel systems?", r"i\s*&\s*e designer", r"design studio",
    # 2026-12-19 feed audit: a recruiter who hires for IT ("IT Recruiter", "Recruiter - Sales, IT & Support"), banking
    # associates covering "Healthcare Services & IT", Amazon's warehouse mechatronics techs, sales and event roles.
    r"(?:it|technical|tech) recruiters?", r"recruiters?\s*[-–,:].{0,40}\bit\b",
    r"campus recruiting", r"investment banking", r"equity research", r"event planner", r"outside sales",
    r"mechatronics(?: (?:&|and) robotics)? technicians?", r"commercial finance", r"earned value",
    r"digital sales (?:coordinator|representative|rep|associate|specialist|executive)", r"data entry jobs?", r"(?:youth|recreation|after ?school|community|public|events?|arts?|library|museum|student) programming (?:coordinator|manager|director|specialist|assistant|associate|producer|lead)", r"educational programming", r"recreation programmers?",
    # 2026-12-24, NEOGOV: public employers' "programming" is events and activities ("Facility Programmer (Ice Arena)",
    # "Director of Public Affairs Programming", "Manager, Programming and Monitoring") unless the title names code work
    r"^(?!.*\b(?:software|computer|applications?|apps?|web|systems?|it|data|plc|cnc|network|analyst|developer|java|python"
    r"|sql|mainframe|cobol|database|robot\w*|controls?|games?|gis|scada)\b)(?=.*\b(?:instructor|activity|activities"
    r"|librarian|recreation|facility|educational|arts?|public affairs|project|youth|adult|teen|library|events?"
    r"|community|monitoring|seasonal|performing|parks?)\b).*?\bprogramm(?:ing|ers?)", r"fleet techs?",
    # 2026-12-20 feed read: workforce "job developers", insurance underwriters and cyber claims, a plant's maintenance &
    # engineering manager, training designers, a title that says "(Non IT)", CDL drivers (Breezy titles carry "UX:").
    r"job developers?", r"(?<!ai )underwriters?", r"cyber claims", r"claims (?:adjuster|examiner|specialist|manager|director)",
    r"maintenance (?:&|and) engineering (?:manager|lead(?:er)?|supervisor|director|superintendent)",
    r"(?:manager|mgr|director|superintendent|supervisor)[,.]?\s+(?:of\s+)?maintenance (?:&|and) engineering", r"learning experience (?:developer|designer)", r"non[- ]?it",
    r"cdl(?:-a)?", r"(?:truck|route|delivery|bus) drivers?",
    # 2026-12-15 feed audit: the engineering manager of a plant, a trainer who writes courses, an aid program's lead.
    # 2026-12-17: "Mechanical Design Engineering Lead" read as IT through "engineering lead".
    r"(?:manufacturing|process|mechanical|civil|structural|industrial|chemical|plant|production|facilities|"
    r"maintenance|construction|hvac|mep|geotechnical|environmental|packaging|piping)(?: design)? engineering "
    r"(?:manager|lead|director|supervisor)", r"(?:training|instructional|course) developer",
    r"program design",
    r"facilit(?:y|ies) (?:operations )?technician", r"(?:head|assistant|associate) coach", r"interpreter",
    # Data center trades: building, cooling, power and moving gear for one, not running its computers (2026-12-17:
    # "Project Manager - Data Center Construction", "Data Center HVAC Technician", "Data Center Logistics Associate").
    # Data center technicians, operations and network engineers stay IT.
    r"data cent(?:er|re)s?[\s,–-]+(?:construction|facilit\w*|hvac|logistics|critical facilities|safety|mechanical|civil|"
    r"structural|cost|scheduler|superintendent|chiller|energy)",
    r"(?:hvac|chiller|construction|logistics|facilit\w*|safety|cost manager|quantity surveyor|superintendent|"
    r"scheduler|civil|structural|mep|mechanical)(?:\s+[\w/&()-]+){0,6}?[\s,–-]+data cent(?:er|re)s?",
    # 2027-01-02, Turner Construction: virtual design & construction (VDC), project executives and electrical
    # project engineers on data center builds.
    r"vdc", r"virtual design (?:&|and) construction", r"(?<!it )(?<!technology )(?<!technical )(?<!software )project executive",
    r"electrical project engineer(?:\s+[\w/&()-]+){0,6}?[\s,–-]+data cent(?:er|re)s?",
    r"data entry", r"data collect(?:or|ion) (?:driver|specialist|associate|technician)", r"data collector",
    r"mapping data collection", r"field data collection", r"retail data", r"security (?:officer|guard|patrol|supervisor|"
    r"agent|screener|professional|shift|manager|associate|specialist)", r"armed|unarmed", r"network marketing",
    r"(?:qa|quality) (?:inspector|technician|auditor|control)", r"cable (?:technician|installer)",
    r"loss prevention", r"medical (?:coder|coding)", r"technologist", r"med tech", r"radiology tech",
    # 2026-12-13, from the overnight Common Crawl boards: hospital iCIMS portals counted as IT for "Physician Coder II",
    # "Remote Hospital Inpatient Coder III", "Coder Audit/Educator (OBGYN/MFM)" (medical billing coders).
    r"(?:inpatient|outpatient|physician|professional|profee|pro fee|risk adjustment|hcc|surgical|surgery|emergency|"
    r"ed|facility|hospital|clinical|certified|hierarchical condition|e/m|radiology|oncology|obgyn) coder",
    r"coder (?:audit\w*|educator|auditor|reviewer)",
    r"(?:product|event) demonstrat\w*", r"retail display installer",
    # 2026-12-12, from the nightly board-list check: "Manager at Bongo Java Coffee Shop", "Corporate Attorney - M&A, AI",
    # "Reporter, Cybersecurity", a "PHP/IOP" (partial hospitalisation) internship, "Sr. MCAT Curriculum Developer",
    # "Experienced Business Developer", "12V Vehicle Electronics Installer", a travel "Program Developer".
    r"coffee shop", r"attorney", r"reporter", r"bureau chief", r"journalist", r"php/iop", r"partial hospitali[sz]ation",
    r"curriculum developer", r"security training", r"creative strategist", r"paid social", r"performance creative",
    r"sere\b", r"\(sere\)", r"business developer", r"vehicle electronics", r"12v", r"destination specialist",
    # 2026-12-12, from the first location-blasting pass: ABA "Behavior Tech / RBT", "Nail Designer/Manicurist",
    # "Per Diem Clinical Research Nurse", paid research-panel gigs, "Wind Turbine Technician".
    r"behaviou?r(?:al)? tech\w*", r"rbt", r"manicurist", r"nail (?:designer|technician|tech|artist)", r"research nurse",
    r"(?:research|study|survey) (?:participant|panelist)", r"panelist", r"focus group", r"turbine technician",
    # "Tech" as short for technician in care and trades (2026-12-02): "tech" alone is kept as "edge", so
    # "Pharmacy Tech", "CT Tech" and "HVAC Tech" reached the IT feed while "Pharmacy Technician" didn't (seen in
    # Corewell Health's and Memorial Hermann's lists). "IT Tech", "Network Tech", "Desktop Support Tech" stay IT.
    r"(?:pharmacy|pharm|surgical|surgery|patient care|care|clinical|ct|x-?ray|mri|ekg|ecg|eeg|echo|ultrasound|"
    r"sonograph\w*|mammograph\w*|respiratory|nurse|nursing|lab|laboratory|sterile processing|central monitoring|"
    r"monitor|telemetry|cardiac|cardiovascular|cath lab|dialysis|ophthalmic|optical|optometric|dental|"
    r"veterinary|vet|anesthesia|emergency|orthopedic|ortho|psych|psychiatric|behavioral health|mental health|"
    r"rehab|rehabilitation|physical therapy|occupational therapy|histology|phlebotomy|neuro|endoscopy|"
    r"radiologic|radiology|cardiology|electrophysiology|ep|imaging|nuclear medicine|interventional|mental|or|hvac|automotive|auto|diesel|lube|tire|"
    r"maintenance|pest|pool|appliance|plumbing|electrical|install|installation|fiber|solar|wind|elevator|"
    r"engineering|"
    # 2026-12-11: hospital cleaning and care jobs from the E-Verify pass ("Floor Tech", "Trash Tech", "Med-Tech")
    r"floor|trash|linen|housekeeping|environmental services|evs|janitorial|custodial|kitchen|dietary|med|"
    # 2026-12-13 audit: "Archery Tech" (Bass Pro), "Theater Tech Counselor", "Computed Tomography Tech"
    r"archery|theater|theatre|stage|computed tomography|tomography|firearms?|bike|bicycle|ski)[ -]techs?",
    r"(?:commercial|domestic|residential) gas engineer|gas safe engineer",  # heating and plumbing, not software
    # 2026-12-13 feed audit (read by a reviewer over the newest 400 feed jobs)
    r"medical records? coder", r"chemist", r"mechanical engineering (?:manager|director|lead|supervisor)",
    r"barista", r"retail sales", r"sales ambassador", r"data input", r"medical laboratory scientist",
    r"registered nurse", r"paid ai training", r"ai (?:writing|training) specialist",
    # 2026-12-14: freelance gigs training AI models on a profession ("Notary - AI Trainer - Freelance", "Surgeon -
    # AI Trainer"), 10x Team's postings topped the Highest-pay sort. Coding ones ("Python Developer - AI Trainer")
    # stay: the work is code.
    r"^(?!.*(?:python|java|software|develop|cod(?:er|ing)|programm|engineer|data scien|sql|full[ -]?stack))"
    r".*ai (?:model )?(?:trainer|tutor)",
    r"(?:vascular|logistics|warehouse|distribution|packaging|process|quality|mic|production|assembly|"
    r"manufacturing|molding|moulding)[ -]techs?",
    # 2026-12-13, an AI second opinion (Groq gpt-oss-20b) over the most common titles labelled IT, read by hand:
    # pet grooming, site project managers, clinical research staff, and sales/HR titles that the description second
    # look kept because a software company's posting names cloud and APIs ("Account Executive" at a SaaS firm).
    r"groom(?:er|ing)?(?: tech| student)?", r"bather",
    r"(?:construction|civil|water|wastewater|environmental|transportation|survey|surveying|structural|geotechnical|"
    r"landscape|interior|architectural|mep|hvac|utility|utilities) project manager", r"project manager\W+construction",
    r"clinical research (?:coordinator|associate|assistant|nurse)", r"water resources", r"architectural designer",
    r"digital coach", r"digital marketing (?:manager|coordinator|specialist|associate)",
    r"(?:enterprise |strategic |senior |sr\.? )?account executive", r"(?:business|sales) development representative",
    r"customer success manager", r"hr manager", r"facebook administrator", r"fb page",
    r"nursing assistant", r"trailer tech", r"ranger", r"accountant", r"tax (?:manager|senior|associate|director)",
    r"valuations? analyst", r"inside sales", r"(?<!technical )(?<!it )(?<!support )account manager",
    r"fire sprinkler", r"hotel maintenance", r"environmental scientist", r"revenue operations", r"sourcer",
    r"project manager\W+(?:water|wastewater|land development|construction|substation|transmission|furniture)",
    r"(?:field|land development|reconstruction|mitigation|on-site|onsite) project manager",
    r"roadway", r"civil design", r"substation", r"transmission line", r"office engineer",
    r"clinical lab(?:oratory)? scientist",
    # 2026-12-19 board review: "PATIENT SAFETY TECH", "ER TECH", "Rad Tech", "Line Tech" (aviation), "Shipping Tech",
    # "CSS Technician" (central sterile supply), "MEDICAL LAB SCIENTIST II", "Laboratory Scientist/MLS/CLS/MT",
    # "Medical Biller and Coder", and a welding inspector's "AWS CWI" (the American Welding Society).
    r"(?:patient safety|er|rad|line|shipping|receiving|sterile)[ -]techs?", r"css technician",
    r"(?:medical )?lab(?:oratory)? scientist", r"mls/cls", r"biller", r"aws cwi", r"cwi", r"welding",
    # 2026-12-19 feed read: Caris's oncology sales reps ("Liquid Product Manager - Texoma"), a city's "Gasoline Roller
    # Engineer" (a road roller driver), "Injury Prevention Data Abstractor", "Warranty Resolution Specialist".
    r"liquid product manager", r"roller engineer", r"data abstractor", r"warranty resolution", r"systems assembler",
)

# Machine-tool and inspection programmers (2026-12-12: "CNC Programmer" matched "programmer" and added machine shops
# from SmartRecruiters' job search): "other" unless the title also names software, data or networks ("Staff Software
# Engineer, CNC Programming", "Technical Data Analyst - CMM", "Automation Engineer (Cisco CNC Upgrade)").
_MACHINING = _words(r"cnc", r"cmm", r"machinist", r"machiniste")
_MACHINING_IT = _words(r"software", r"data", r"developer", r"cisco", r"network", r"cloud", r"database", r"it")

_TECH = _words(
    # software
    r"software", r"developer", r"programmer", r"programming", r"coder", r"full[ -]?stack",
    r"(?:front|back)[ -]?end (?:engineer|developer|dev|software|web|ui)", r"(?:front|back)end", r"web (?:engineer|developer|designer)", r"ios", r"android", r"mobile (?:engineer|developer)",
    r"devops", r"devsecops", r"sre", r"site reliability", r"platform engineer(?:ing)?", r"sdet", r"sde", r"swe",
    r"test automation", r"automation engineer", r"tosca", r"selenium", r"cypress", r"playwright",
    r"service reliability", r"software quality",
    # second fresh sample (2026-11-19): middleware admins, in-car software, quant research
    r"was admin", r"websphere", r"weblogic", r"jboss", r"tomcat", r"middleware", r"infotainment",
    r"quantitative research(?:er)?",
    # enterprise software products (consultants, admins and developers on them are IT)
    r"tririga", r"maximo", r"guidewire", r"pega(?:systems)?", r"mulesoft", r"informatica", r"appian",
    r"outsystems", r"kofax", r"epic (?:analyst|consultant|application|certified)", r"cerner", r"murex",
    r"tibco", r"boomi", r"snowflake", r"databricks", r"splunk", r"okta", r"(?:software|qa) (?:test|tester|testing|qa)", r"qa engineer",
    r"quality assurance (?:engineer|analyst)", r"application(?:s)? (?:developer|engineer|architect|support|analyst)",
    r"api", r"java", r"python", r"\.net", r"c\+\+", r"c#", r"golang", r"rust (?:developer|engineer)",
    r"ruby (?:on rails|developer|engineer)", r"php", r"javascript", r"typescript", r"react", r"angular",
    r"node\.?js", r"scala", r"kotlin", r"swift developer", r"firmware", r"embedded",
    r"game (?:developer|engineer|programmer)", r"forward[ -]deployed", r"member of (?:the )?(?:technical|data) staff",
    r"mts", r"founding (?:engineer|developer|data)", r"integration(?:s)? (?:engineer|developer|specialist|analyst)",
    r"(?:product|customer|technical|application|production|it) support engineer", r"support engineer",
    r"tech(?:nical)? lead", r"engineering (?:manager|lead|director)", r"(?:head|director|vp|vice president) of "
    r"engineering", r"knowledge engineer",
    r"(?:cloud|it|software|data|platform|network|systems?|compute|ai|ml|core|production) infrastructure",
    r"infrastructure (?:engineer|engineering|software|architect|platform|automation|operations)",
    # data and AI
    r"data (?:scientist|science|engineer|engineering|analyst|analytics|architect|modeler|modeller|warehouse|"
    r"platform|governance|steward|quality|management|integration|specialist|visualization|operations|center|"
    r"centre|lead|manager|product|infrastructure|annotation|labeling|labelling|associate)",
    r"analytics", r"business intelligence", r"bi (?:developer|analyst|engineer)", r"power bi", r"tableau", r"etl",
    r"big data", r"machine learning", r"ml", r"mlops", r"deep learning", r"artificial intelligence", r"ai",
    r"llm", r"large language model", r"nlp", r"computer vision", r"generative ai", r"genai", r"prompt engineer",
    r"quantitative (?:developer|researcher|analyst)", r"statistician", r"research scientist", r"bioinformatic\w*",
    r"cheminformatic\w*",
    # infrastructure and cloud
    r"cloud", r"aws", r"azure", r"gcp", r"kubernetes", r"network (?:engineer|administrator|architect|analyst|"
    r"technician|specialist|operations)", r"(?:systems?|linux|windows|unix) administrator", r"sysadmin",
    r"system(?:s)? (?:analyst|integrator)", r"database", r"dba", r"sql", r"storage engineer", r"virtualization",
    r"vmware", r"mainframe", r"telecom(?:munications)? engineer", r"linux", r"unix",
    # security
    r"cyber ?security", r"cyber", r"information security", r"infosec", r"information protection",
    r"html", r"css",  # "HTML/CSS Fresher" (2026-12-11 sample of hidden jobs)
    r"security (?:engineer|architect|analyst|"
    r"operations|researcher|consultant)", r"soc analyst", r"penetration tester", r"pen tester", r"appsec",
    r"identity (?:and|&) access", r"iam (?:engineer|analyst)", r"threat (?:intelligence|hunter)",
    # IT and enterprise systems
    r"information technology", r"help ?desk", r"service desk", r"desktop support", r"technical support",
    r"tech support", r"computer", r"technology (?:analyst|consultant|specialist|manager|lead)",
    r"salesforce", r"servicenow", r"sap", r"oracle (?:developer|dba|consultant|analyst)", r"workday (?:analyst|"
    r"consultant|integration|developer|hcm)", r"erp", r"crm (?:developer|administrator|analyst)",
    r"dynamics 365", r"sharepoint", r"blockchain", r"robotics software", r"(?:cloud|solutions?|technical|"
    r"enterprise|software|data|security|network|ai|ml) architect", r"chief (?:technology|information|data) officer",
    r"cto", r"cio",
)

# An engineer, analyst or designer of something that isn't IT: "other", even though the bare word would be kept.
_NON_IT_KIND = _words(
    r"(?:mechanical|civil|structural|manufacturing|process|industrial|chemical|geotechnical|environmental|"
    r"facilit(?:y|ies)|building|maintenance|safety|commissioning|construction|field service|service|stationary|"
    r"operating|plant|packaging|piping|hvac|petroleum|mining|nuclear|biomedical|clinical|supplier quality|"
    r"quality|validation|reliability|equipment|production|traffic|transportation|water|wastewater|"
    r"highway|bridge|survey|cost|estimating|marine|aerospace|propulsion|materials|metallurgical|welding|"
    r"tooling|mold|resident|project|continuous improvement|lean|sound|audio|broadcast|elevator|boiler|"
    r"locomotive|rail|fire protection|energy|solar|wind|power plant|utility) (?:engineer\w*|designer|drafter|"
    r"technician)",
    r"(?:financial|finance|fp&a|credit|tax|treasury|payroll|pricing|accounting|compensation|benefits|procurement|"
    r"purchasing|supply chain|logistics|inventory|audit|compliance|marketing|sales operations|sales|"
    r"behavior|behaviour|bcba|claims|underwriting|loan|investment|equity research|risk|fraud|kyc|aml|"
    r"client relationship|operations|merchandise|merchandising|planning|demand|budget|grants|policy|"
    r"intelligence|crime|research|hr|people|workforce|labor|real estate|leasing|lease|title|mortgage) analyst",
    r"(?:graphic|interior|fashion|floral|kitchen|landscape|instructional|brand|visual|apparel|textile|jewelry|"
    r"mechanical|electrical|lighting|exhibit|set|costume|print|packaging) designer",
    r"(?:project|landscape|licensed|registered|design) architect", r"technical (?:recruiter|sales|trainer)",
    r"engineering (?:technician|intern|aide|assistant|operations technician)", r"(?:mechanical|civil|"
    r"electrical|chemical|industrial) engineering", r"quantity surveyor",
    # 2026-12-22, NY State Jobs: the discipline written in brackets after the title ("Professional Engineer 1
    # (Civil/Transportation)", "Assistant Engineer (Mechanical)"), and plant utilities engineers (boiler plants).
    r"(?:engineer\w*|architect|designer)(?:\s+(?:\d|[ivx]+|trainee|senior|junior|assistant))*\s*\(\s*(?:civil|structural|"
    r"mechanical|construction|transportation|environmental|geotechnical|sanitary|highway|bridge|traffic|hydraulic|"
    r"materials|hvac|plumbing)\b",
    r"utilities engineer\w*",
)

# Could be IT, and dropping a real IT job is the worse mistake: kept as "edge".
_EDGE = _words(
    r"tier ?[123] (?:support )?technician", r"incident response",  # 2026-12-17: late, so "Cyber... Incident Response" stays IT
    r"engineer\w*", r"analyst", r"architect", r"scientist", r"technical", r"technology", r"systems?",
    r"designer", r"digital", r"automation", r"robotics", r"product (?:manager|owner|management|lead|director|"
    r"analyst|specialist)", r"head of product", r"program manager", r"project manager", r"scrum master",
    r"agile coach", r"ux", r"ui", r"user experience", r"user interface", r"pre-?sales", r"asic", r"fpga",
    r"implementation (?:specialist|consultant|manager)", r"operations research", r"actuar(?:y|ial)", r"quantitative",
    r"research", r"r&d", r"informatics", r"platform", r"tech", r"cpu", r"silicon", r"semiconductor design",
    r"design verification", r"verification",
)

# A title that mentions data or AI is never dropped (only data entry and data collection, in _NOT_TECH, are): the
# LinkedIn list of startups hiring for data (2026-11-19) had "Safety Engineer (Data)", "Data Partnerships" and
# "Data Acquisition Lead", which the engineer/analyst rules alone would have dropped.
_DATA_OR_AI = _words(r"data", r"ai", r"ml", r"llm", r"models?", r"algorithms?", r"gpu", r"compute")

_STORE_TAIL = re.compile(r"\s*[-,]?\s*Store\s*#.*$", re.I)
# St. Cloud (Minnesota, Florida) is a city, not the cloud: "Brand Ambassador - St. Cloud, FL" and "Nurse - St
# Cloud Hospital" read as IT (2026-12-20).
_CLOUD_CITY = re.compile(r"\b(?:St\.?|Saint)\s+Cloud\b", re.I)
# Cypress the place (Cypress, TX; Cypress Creek), not the testing tool (2026-12-20: a nurse practitioner job was IT).
_CYPRESS_PLACE = re.compile(r"(?<=\d )Cypress\b|\b(?:Baker\s+|Barker\s+)?Cypress(?=$|\s*\(ages|,\s*[A-Z]{2}\b|\s+(?:Creek|Gardens|Point|Woods|Lake|Station|Bay|Hills|Ridge|Springs|Pkwy|Parkway|Rd|Road|Blvd)\b)")

# "IT" only in capitals: a lowercase "it" is the pronoun ("Make it happen").
_IT = re.compile(r"(?<![A-Za-z0-9])IT(?![A-Za-z0-9])")


def classify(title: str) -> str:
    """'tech', 'edge' or 'other' for a job title."""
    t = (title or "").strip()
    # A store address after "Store#" is not part of the role: Starbucks' "barista - Store# 84486, S MISSION &
    # APPIAN WAY" read as IT (Appian, a low-code platform), as did "... CYPRESS CREEK" (Cypress, a test tool).
    t = _CYPRESS_PLACE.sub("Place-City", _CLOUD_CITY.sub("Saint-City", _STORE_TAIL.sub("", t))).strip()
    if not t:
        return "other"
    if _NOT_TECH_FIRST.search(t) or _NEVER_RESCUED.search(t) or _PLACEHOLDER.search(t):
        return "other"
    if _TECH_FIRST.search(t) or _CODE_TITLE.search(t):
        return "tech"
    if _EDGE_FIRST.search(t):
        return "edge"
    if _NOT_TECH.search(t):
        return "other"
    if _MACHINING.search(t) and not _MACHINING_IT.search(t):
        return "other"
    if _TECH.search(t) or _IT.search(t):
        return "tech"
    if _DATA_OR_AI.search(t):
        return "edge"
    if _NON_IT_KIND.search(t):
        return "other"
    if _EDGE.search(t):
        return "edge"
    return "other"


# A title naming code work is IT whatever business word sits beside it: "VP - Java Lead for Investment Banking
# Advisory Technology", "Food Safety Data Intelligence Data Governance Specialist" (2026-12-20 relabel read).
_CODE_TITLE = _words(r"java(?!\s*(?:cafe|coffee|house))", r"python", r"c\+\+", r"golang", r"\.net", r"typescript",
                     r"software (?:engineer|developer|architect)", r"data (?:engineer|governance|scientist|architect)",
                     r"devops", r"full[- ]?stack", r"(?:front|back)[- ]?end (?:developer|engineer)", r"sre")


def ruled_out(title: str) -> bool:
    """Whether a rule says this title is not IT (_NOT_TECH_FIRST, or _NOT_TECH unless an IT rule comes first): an AI
    review that called the title IT never overrides it (2026-12-20: "CNC Programmer", "Customer Service Technician",
    "Senior Technical Recruiter" had been rescued that way)."""
    t = _CYPRESS_PLACE.sub("Place-City", _CLOUD_CITY.sub("Saint-City", _STORE_TAIL.sub("", (title or "").strip()))).strip()
    if _NOT_TECH_FIRST.search(t) or _NEVER_RESCUED.search(t) or _PLACEHOLDER.search(t):
        return True
    if _TECH_FIRST.search(t) or _CODE_TITLE.search(t) or _EDGE_FIRST.search(t):
        return False
    return bool(_NOT_TECH.search(t)) or bool(_MACHINING.search(t) and not _MACHINING_IT.search(t))


def keep(title: str) -> bool:
    """Whether an IT-only FreshJobs keeps this job: everything but clearly non-IT titles."""
    return classify(title) != "other"


# Tech signals in a description: tools and practices only IT work names. One alone isn't enough ("SQL a plus" in
# a finance job, "Python" in a lab job); two different ones are.
_DESC_SIGNALS = {
    "python": r"python", "java": r"java(?!\s*(?:cafe|coffee|house))", "javascript": r"javascript|typescript",
    "c-family": r"c\+\+|c#|golang|rust programming|scala|kotlin|swift(?:ui)?(?= development)",
    "sql": r"sql|postgres(?:ql)?|mysql|snowflake|bigquery|redshift|databricks", "web": r"react(?:\.?js| native)|(?-i:React)(?!\s+(?:calmly|quickly|appropriately|promptly|accordingly|to\b))|"
    # "react" in any case was the React framework: "interpret, adapt, and react calmly" made dietitians IT (2026-12-14)
    r"angular|vue\.?js|"
    r"node\.?js|django|flask|spring boot|\.net|graphql|rest(?:ful)? apis?|api (?:design|development|integrations?)",
    "cloud": r"aws|azure|gcp|google cloud|cloud (?:platform|infrastructure|computing|services)",
    "containers": r"kubernetes|docker|terraform|ansible|helm charts?", "ci": r"ci/cd|continuous integration|jenkins|github actions", "git": r"github|gitlab|bitbucket|git (?:workflows?|repositor\w*)|version control", "linux": r"linux|unix|bash|shell scripting",
    "software": r"software (?:development|engineering|design|architecture|lifecycle)|sdlc|code reviews?|"
    r"writing code|source code|codebase", "ml": r"machine learning|deep learning|pytorch|tensorflow|llms?|"
    r"large language models?|neural networks?|nlp|data science", "data": r"data (?:pipelines?|engineering|"
    r"warehous\w*|modeling|lake\w*)|etl|airflow|spark|kafka|dbt", "bi": r"tableau|power bi|looker",
    "security": r"cyber ?security|siem|penetration testing|vulnerability (?:management|assessment)|soc 2|"
    r"incident response|firewalls?", "it": r"active directory|help ?desk|ticketing|servicenow|jira|"
    r"network(?:ing)? (?:infrastructure|administration|protocols)|tcp/ip|vmware|office 365 administration",
    "erp": r"salesforce|sap|workday (?:hcm|integrations?)|oracle (?:ebs|fusion|cloud)|netsuite",
}
_DESC_PATTERNS = {k: re.compile(f"(?<![a-z0-9])(?:{p})(?![a-z0-9])", re.I) for k, p in _DESC_SIGNALS.items()}
DESC_SIGNALS_NEEDED = 2
# Signals that alone are enough: code in these is written for an IT job ("Automotive Infotainment", whose
# description named only Python, was dropped in the second hand-labelled sample, 2026-11-19).
_STRONG = {"python", "java", "javascript", "c-family", "web", "containers"}


# A business job's description often names the company's tools (Salesforce, Tableau, "cloud", "security"): a
# sales, finance, marketing or recruiting title is kept by its description only when it reads like data work,
# Python or SQL together with ML or data pipelines (2026-12-17: of 521 jobs kept by their descriptions among the
# newest 40,000, most were Financial Analysts, Deal Desk, Partner Sales, Total Rewards, Events, Marketing).
_BUSINESS_TITLE = _words(
    r"sales", r"marketing", r"finance", r"financial", r"accounting", r"accountant", r"recruit\w*", r"talent",
    r"total rewards", r"compensation", r"benefits", r"payroll", r"procurement", r"purchasing", r"supply chain",
    r"planner", r"deal desk", r"renewals", r"partnerships?", r"business development", r"brand", r"events?",
    r"legal", r"counsel", r"compliance", r"regulatory", r"billing", r"enablement", r"onboarding", r"chief of staff",
    r"subcontracts?", r"contracts? administrator", r"distribution", r"inventory", r"logistics", r"wholesale",
    r"pricing", r"fincrime", r"go-to-market", r"gtm", r"account (?:executive|manager|director)", r"customer success",
    r"market manager", r"workforce planning", r"merchandis\w*",
    # 2026-12-20 checkup: kept by fundraising CRMs (Salesforce, Tableau), audit tools or a lone "Python".
    r"(?:manager|director|officer),? development", r"development (?:officer|director|associate)", r"fundrais\w*",
    r"donor", r"philanthrop\w*", r"navigator", r"(?:internal )?audit(?:or|ors|ing)?", r"category", r"investment",
    r"graphic design\w*", r"psychometric\w*",
)
_DATA_WORK = ({"python", "sql"}, {"ml", "data"})
# ...unless the title also names IT work: "Senior Security Risk & Compliance Analyst" is cybersecurity.
_BUSINESS_BUT_IT = _words(r"security", r"cyber\w*", r"grc", r"information", r"systems?", r"technology", r"software",
                           r"(?-i:IS|IT) (?:internal )?audit\w*")


def description_signals(description: str) -> set[str]:
    """Which kinds of tech signal a description names (first 6,000 characters)."""
    text = (description or "")[:6000]
    return {k for k, p in _DESC_PATTERNS.items() if p.search(text)}


# A hotel's "Engineering Manager" / "Director of Engineering" / "Chief Engineer" runs building maintenance, not
# software (2026-12-17: Make Ready II's only "IT" job was The Joseph hotel's Engineering Manager). Only when the
# posting is a hotel's and names no tech signal at all.
_HOTEL_ENGINEERING_TITLE = re.compile(
    r"(?i)(?<!\w)(?:(?:assistant\s+)?director\s+of\s+engineering|engineering\s+(?:manager|supervisor|director)|"
    r"chief\s+engineer|assistant\s+chief\s+engineer)(?!\w)")
_HOTEL = re.compile(r"(?i)(?<!\w)(?:hotel|resort|inn\s*&\s*suites|hospitality|guestrooms?|marriott|hilton|hyatt)(?!\w)")


# A plain "QA Engineer" / "Quality Assurance Engineer" title is software QA, unless the posting is a factory's quality
# job (machinists, fabrication, assembly lines, ISO 9001/AS9100, GD&T, CMM) and names no tech signal (2026-12-17:
# Terra Sonic, a drill-rig maker).
_PLAIN_QA_TITLE = re.compile(
    r"(?i)^\s*(?:(?:senior|sr\.?|junior|jr\.?|lead|staff|principal)\s+)?(?:qa|q\.a\.|quality\s+assurance)\s+engineer"
    r"(?:\s+(?:i{1,3}|iv|[1-4]))?\s*$")
_FACTORY = re.compile(
    r"(?i)(?<!\w)(?:machinists?|fabricat\w*|welders?|welding|assembly\s+(?:line|personnel|technicians?)|"
    r"shop\s+floor|manufacturing\s+(?:floor|departments?|engineers?|processes)|iso\s*9001|as\s*9100|iatf|gd&t|cmm|"
    r"first\s+article|ppap|castings?|machined)(?!\w)")


def classify_job(title: str, description: str = "") -> str:
    """classify() on the title, then a second look at the description for titles labelled "other": two different
    tech signals make it "edge" (kept). Vague titles ("Consultant", "Associate", "Rotational Program") hide IT jobs
    that only the description shows (2026-11-19, before any job is dropped)."""
    label = classify(title)
    if label != "other" and _HOTEL_ENGINEERING_TITLE.search(title or "") and _HOTEL.search((description or "")[:2000]) \
            and not description_signals(description):
        return "other"
    if label != "other" and _PLAIN_QA_TITLE.search(title or "") and \
            len(set(m.lower() for m in _FACTORY.findall((description or "")[:3000]))) >= 2 and \
            not description_signals(description):
        return "other"
    if label == "other" and not _NOT_TECH.search((title or "").strip()) and not _PLACEHOLDER.search(title or "") \
            and not _NEVER_RESCUED.search(title or ""):  # recruiters, coders, teaching posts
        found = description_signals(description)
        if _BUSINESS_TITLE.search(title or "") and not _BUSINESS_BUT_IT.search(title or "") and \
                not all(found & group for group in _DATA_WORK):
            return label
        if len(found) >= DESC_SIGNALS_NEEDED or found & _STRONG:
            return "edge"
    return label
