"""The IT-job classifier (pipeline/tech_roles.py). Every title here came from the live feed on 2026-11-19, or from
the LinkedIn list of startups hiring for data the user shared that day. Dropping a real IT job is the worse mistake,
so "other" (the only group that may be dropped) must be clearly non-IT."""

import pytest

from app.pipeline.tech_roles import classify, classify_job, keep

TECH = [
    "Staff Software Engineer, CNC Programming", "Technical Data Analyst - CMM", "Automation Engineer (Cisco CNC Upgrade)",
    "HTML/CSS Fresher", "Information Protection Advisor",  # missed in a 2026-12-11 sample of hidden jobs
    "Nurse Informaticist", "Clinical Informatics Specialist",  # clinical informatics is IT (2026-12-12)
    "Senior Software Engineer", "Data Analyst", "IT Support Specialist", "Machine Learning Engineer",
    "Cybersecurity Analyst", "Cloud Architect", "Python Developer", "Salesforce Administrator", "Help Desk Technician",
    "Network Engineer", "Forward Deployed Engineer", "Member of Technical Staff", "Founding Engineer",
    "USA_Developer", "Data Center Technician", "Large Language Model Architect", "Integration Engineer",
    "Customer Support Engineer", "Technical Lead", "Security Engineer", "Node.js Developer", "Ruby on Rails Engineer",
    "Director of IT", "Temp to perm :: Unix/Linux Senior Administrator",
    "Junior Information System Security Officer (ISSO)", "Senior Manager, Core Infrastructure Engineering",
    "Senior Frontend Engineer", "Back End Developer", "Member of Data Staff (Analytics Engineer)",
    # the hand-labelled 500 (2026-11-19)
    "TOSCA Quality Engineer", "IBM Tririga Consultant", "Service Reliability Engineer, G&A Solutions Engineering",
    # the second, fresh 500
    "WAS Admin", "Automotive Infotainment", "Quantitative Research Analyst",
    "eDiscovery Litigation Technologist (Top Secret Clearance Required)",
]
KEPT_EDGE = [
    "Senior Engineer", "Engineer", "Analyst", "Product Manager", "Business Analyst", "Test Engineer",
    "System Engineer", "Electrical Engineer", "GTM Engineer", "Product Analyst", "Head of Product",
    "CPU Core Design Verification Testbench Lead", "Safety Engineer (Data)", "Data Partnerships",
    "Data Acquisition Lead", "Delivery Engineer, Frontier Data Products", "Senior Robotics Engineer, Data Collection",
]
OTHER = [
    "CNC Programmer", "CNC Machinist/Programmer", "QA CMM Programmer / Inspector", "Manager at Bongo Java Coffee Shop",
    "Corporate Attorney \u2013 M&A, AI & Emerging Technology", "Reporter, Cybersecurity",
    "2027 AWA Internship & Practicum: Work with Adolescents in a PHP/IOP Setting", "Sr. MCAT Curriculum Developer",
    "Experienced Business Developer / Sales Leader - Commercial Landscape Maintenance",
    "Integration Specialist \u2013 12V Vehicle Electronics Installer",
    "Destination Specialist / Program Developer \u2013 Australia/New Zealand",
    "Behavior Tech / Registered Behavior Technician (RBT)",
    "Nail Designer/Manicurist",
    "Per Diem Clinical Research Nurse - Home Visits",
    "Work From Home - Research Panelist and Focus Group",
    "Consumer Opinion Research Participant",
    "Wind Turbine Technician - Tech One Program",
    "Data Entry Clerk", "Security Officer Armed Patrol", "Target Security Specialist", "Store Associate",
    "Mechanical Engineer", "Registered Nurse", "Maintenance Technician", "Paramedic", "QA Inspector",
    "Senior Accountant", "HVAC Technician", "Waiter", "Ruby Tuesday Server", "Make it happen Associate",
    "Financial Analyst", "CT Technologist", "Product/Event Demonstrator", "Project Engineer", "Quality Engineer",
    "Graphic Designer", "Production Supervisor", "Field Service Engineer", "Technical Recruiter",
    "Board Certified Behavior Analyst (BCBA)", "Supply Chain Analyst", "Mapping Data Collection Driver",
    "Security Officer Patrol", "Daytime Cashier/ Front End Ambassator",
    "Associate Director - Project Controls | Defence & Infrastructure", "Semiconductor Equipment Engineer - 2nd Shift",
]


@pytest.mark.parametrize("title", TECH)
def test_clear_it_roles(title):
    assert classify(title) == "tech"


@pytest.mark.parametrize("title", KEPT_EDGE)
def test_could_be_it_is_kept(title):
    assert classify(title) == "edge" and keep(title)


@pytest.mark.parametrize("title", OTHER)
def test_clearly_not_it(title):
    assert classify(title) == "other" and not keep(title)


def test_the_description_rescues_a_vague_title_but_not_a_lone_tool():
    from app.pipeline.tech_roles import classify_job

    assert classify_job("Consultant", "You will build data pipelines in Python and SQL on AWS.") == "edge"
    assert classify_job("Financial Analyst", "Advanced Excel; SQL a plus.") == "other"
    assert classify_job("Security Officer", "Python AWS Kubernetes") == "other"  # never for clearly non-IT titles
    assert classify_job("Vehicle Program Role", "You will write Python tools for our team") == "edge"  # one strong
    assert classify_job("Store Associate", "Use our POS software; git along with the team; API production") == "other"


@pytest.mark.parametrize("title", [
    "Pharmacy Tech", "Pharmacy Technician / Pharm Tech Apprenticeship", "Event Programming Associate", "Surgical Tech", "Patient Care Tech", "CT/X-ray Tech Nights Willis ED", "PRN CT Tech Willis ED",
    "Mammography Tech - PRN, Woodlands & Spring CCC", "Respiratory Tech Graduate", "Nurse Tech Emergency Department",
    "Central Monitoring Tech", "Lab Tech", "Sterile Processing Tech", "EKG Tech", "Ultrasound Tech", "HVAC Tech",
    "OR Tech", "Dialysis Tech II",
    # 2026-12-11, from boards the E-Verify pass added
    "PT Floor Tech | Bellflower Behavioral Health Hospital", "PM Trash Tech | Glenwood Regional Medical Center",
    "Part Time Trash & Linen Tech | The Med. Center of SE Texas", "Med-Tech", "Housekeeping Tech", "EVS Tech",
])
def test_care_and_trade_techs_are_not_it(title):
    """2026-12-02: "Tech" short for technician kept these in the IT feed (Corewell Health, Memorial Hermann)."""
    assert classify(title) == "other"


@pytest.mark.parametrize("title", ["IT Tech", "Desktop Support Tech", "Network Tech", "Tech Support Specialist",
                                   "Tech Lead", "Data Center Tech"])
def test_it_techs_are_still_kept(title):
    assert classify(title) != "other"


@pytest.mark.parametrize("title", ["Physician Coder II", "Remote Hospital Inpatient Coder III - Ascension",
                                   "Coder Audit/Educator (OBGYN/MFM)", "Outpatient Coder", "Risk Adjustment Coder",
                                   "Certified Professional Coder"])
def test_medical_billing_coders_are_not_it(title):
    assert classify(title) == "other"


@pytest.mark.parametrize("title", ["Python Coder", "Software Coder"])
def test_software_coders_stay_it(title):
    assert classify(title) == "tech"


def test_venue_and_trade_techs_and_gas_engineers_are_not_it():
    """2026-12-13 audit: kept as "could be IT" in the feed."""
    for title in ("Archery Tech", "Theater Tech Counselor", "Computed Tomography Tech", "Stage Tech",
                  "Commercial Gas Engineer", "Domestic Gas Engineer"):
        assert classify(title) == "other", title
    for title in ("Network Tech", "IT Tech", "Data Center Tech", "Natural Gas Engineer - Pipeline Data"):
        assert classify(title) != "other", title


def test_feed_audit_2026_12_13_non_it_titles():
    """Titles a reviewer found labelled IT among the newest 400 feed jobs (2026-12-13)."""
    for t in ["barista - Store# 71479, TUCKERTON RD AND CYPRESS CREEK BEND",
              "barista - Store# 84486, S MISSION & APPIAN WAY", "Experienced Inpatient Medical Record Coder",
              "Technical Support Chemist", "Mechanical Engineering Manager", "Echo Vascular Tech - PRN",
              "Retail Sales Ambassador - Designer Handbags", "Logistics Tech - Logistics - PT - Night",
              "Distribution Warehouse Tech", "PACKAGING TECH 2-CND - 300835", "Plastic Injection Set-up/Process Tech",
              "Data Input Clerk", "US-Based CPAs: Paid AI Training for Accounting Tasks", "AI Writing Specialist",
              "Medical Laboratory Scientist", "Registered Nurse-Review Analyst"]:
        assert classify(t) == "other", t
    for t in ["QA Engineer - Cypress", "Appian Developer", "Cheminformatics Scientist",
              "Software Engineer, AI Training Infrastructure", "AI Trainer Platform Engineer", "IT Tech"]:
        assert classify(t) == "tech", t


def test_ai_second_opinion_2026_12_13_non_it_titles():
    """Titles an AI second opinion called non-IT, confirmed by hand; real IT look-alikes stay."""
    for t in ["Account Executive", "Enterprise Account Executive", "Business Development Representative",
              "Customer Success Manager", "Construction Project Manager", "Project Manager, Construction",
              "Clinical Research Coordinator", "Groom Tech in Training, Petsense", "Groom Student / Groom Tech (Bather)",
              "Water Resources Engineer", "Digital Marketing Manager", "Architectural Designer", "(USA) Digital Coach",
              "Facebook Administrator - Paid Internship"]:
        assert classify(t) == "other", t
    assert classify_job("Account Executive", "Python, SQL, AWS cloud, Kubernetes, CI/CD, machine learning") == "other"
    for t in ["Data Center Technician", "Business Systems Analyst", "IT Project Manager", "Software Project Manager"]:
        assert classify(t) == "tech", t
    for t in ["Project Manager", "Solutions Engineer", "Sales Engineer", "Technical Account Manager"]:
        assert classify(t) == "edge", t


def test_ai_second_opinion_2026_12_13_more_non_it_titles():
    for t in ["Certified Nursing Assistant / Aide C.N.A.", "Senior Accountant", "Tax Manager - Technology Industry",
              "Valuations Analyst", "Inside Sales Representative", "Account Manager",
              "Senior Substation Engineer 2 - Grid", "Lead Transmission Line Engineer 2 - Grid", "Roadway Engineer",
              "Project Manager - Water/Wastewater", "Field Project Manager", "Office Engineer", "Technical Sourcer",
              "Clinical Laboratory Scientist I - 3rd Shift", "Engineer (Hotel Maintenance)", "Fire Sprinkler Designer"]:
        assert classify(t) == "other", t
    for t in ["Technical Account Manager", "Senior Software Engineer (Onsite)", "IT Technician", "Senior FPGA Engineer",
              "Data Center Technician Night Role"]:
        assert classify(t) != "other", t


def test_ai_second_opinion_2026_12_13_hidden_it_titles():
    """IT titles an AI second opinion found among jobs labelled "other" (read by hand)."""
    for t in ["IT Security Specialist", "Deskside Support", "Dynamic Server Support", "PC Technician",
              "Desktop Technician", "Engineering Operations Technician, ADC InfraOps DCEO",
              "Contractor SAP Security Officer (CSSO)", "Data Security Analyst"]:
        assert classify(t) == "tech", t
    for t in ["Production Support", "Hardware Technician", "LMS Administrator", "Configuration Management Specialist",
              "Operations Research Analyst", "Systems Engineering Intern", "Actuarial Analyst"]:
        assert classify(t) == "edge", t
    for t in ["Security Officer", "Security Officer Part Time Access Control"]:
        assert classify(t) == "other", t


def test_sere_training_roles_are_not_it():
    """Military survival training (SERE) curriculum roles, found on a new board 2026-12-13."""
    assert classify("Survive, Evade, Resist, Escape (SERE) Wing Developer") == "other"
    assert classify("Software Developer") == "tech"


def test_relabel_review_2026_12_14_it_titles_kept():
    """IT titles found hidden after the full relabel: network roles, IT technologists, data roles in sales teams."""
    for t in ["Network Admin", "Senior Java Technologist - Vice President", "Data Analyst - Revenue Operations",
              "AI & Automation Engineer, Revenue Operations", "Technical Support Account Manager"]:
        assert classify(t) == "tech", t
    for t in ["Network Operator", "Manager, Network Deployment", "Director of Network and Security Services",
              "Senior Creative Technologist, AI", "Web Accessibility Evaluator"]:
        assert classify(t) == "edge", t
    for t in ["Provider Network Support", "Radiologic Technologist", "Revenue Operations Manager", "Account Manager",
              "Network Estate Planning Attorney"]:
        assert classify(t) == "other", t


def test_feed_audit_2026_12_14():
    from app.pipeline.tech_roles import description_signals

    # "react calmly" is not the React framework: a dietitian's posting made it IT
    assert classify_job("Registered Dietitian", "Able to interpret, adapt, and react calmly under stress.") == "other"
    assert "web" in description_signals("Build UIs in React and TypeScript")
    for t in ["Security Training and Support Supervisor AI Company", "AI Creative Strategist, Paid Social"]:
        assert classify(t) == "other", t


def test_ai_trainer_gigs_are_not_it_unless_the_work_is_code():
    from app.pipeline.tech_roles import classify
    assert classify("Notary / Candidate Notary - AI Trainer - Freelance - 8-20 hrs/week - Remote") == "other"
    assert classify("Surgeon - AI Trainer") == "other"
    assert classify("AI Tutor - Chemistry") == "other"
    assert classify("Python Developer - AI Trainer") == "tech"
    assert classify("AI Engineer") == "tech"


def test_plant_engineering_managers_and_course_writers_are_not_it():
    # 2026-12-15 feed audit.
    for t in ("Manufacturing Engineering Manager", "Process Engineering Manager", "Training Developer / Instructor",
              "Instructional Developer", "Senior Technical Lead, Program Design, Agriculture"):
        assert classify(t) == "other", t
    for t in ("Software Engineering Manager", "Engineering Manager, Data Platform", "Data Engineering Manager",
              "Quality Engineering Manager",
              "Full Stack Developer", "Salesforce Developer"):
        assert classify(t) != "other", t


def test_a_hotels_engineering_manager_is_not_it_but_a_hotel_tech_companys_is():
    from app.pipeline.tech_roles import classify_job
    hotel = ("ENGINEERING MANAGER The Joseph, a Luxury Collection Hotel, Nashville. Oversee the maintenance of "
             "guestrooms, HVAC, boilers and life-safety systems for the hotel.")
    assert classify_job("Engineering Manager", hotel) == "other"
    assert classify_job("Director of Engineering", "Our resort needs a leader for its plumbing team.") == "other"
    software = ("Hilton's technology team builds our booking platform. You will lead engineers working in Java, "
                "AWS and Kubernetes on hotel reservation services.")
    assert classify_job("Engineering Manager", software) != "other"
    assert classify_job("Engineering Manager", "Lead our platform team.") != "other"

def test_a_factorys_qa_engineer_is_not_it_but_a_software_qa_engineer_is():
    factory = ("The QA Engineer maintains a front-line presence in our manufacturing departments, working with machinists, "
               "fabricators and assembly personnel. Experience with GD&T, CMM and ISO 9001 audits.")
    assert classify_job("QA Engineer", factory) == "other"
    assert classify_job("Senior Quality Assurance Engineer", factory) == "other"
    software = factory + " You will write automated tests in Python with Selenium and run them in CI/CD."
    assert classify_job("QA Engineer", software) != "other"
    assert classify_job("QA Automation Engineer", factory) != "other"
    assert classify_job("QA Engineer", "Test our web and mobile apps; write test plans and file bugs.") != "other"
    assert classify_job("QA Engineer", "We make castings. Our ISO 9001 plant ships parts.") == "other"


def test_qualified_engineering_leads_and_managers_are_not_it():
    for title in ("Mechanical Design Engineering Lead", "Civil Engineering Lead", "HVAC Engineering Lead",
                  "Structural Engineering Director", "Construction Engineering Manager"):
        assert classify(title) == "other", title
    for title in ("Software Engineering Lead", "Engineering Lead", "Data Engineering Lead", "Test Engineering Lead",
                  "Platform Engineering Manager"):
        assert classify(title) != "other", title


def test_it_titles_that_only_descriptions_used_to_keep():
    for title in ("Red Team Operator, Network", "Server Technician", "End User Computing Services Administrator",
                  "Mobile Device Support Specialist (Tier 2)", "Director of Application Development",
                  "Applied Protocol Cryptographer", "AIML Resident - Siri Speech", "Oracle OIC /VBCS consultant",
                  "Oracle Fusion Projects Consultant", "Manual Quality Engineer", "Principal, Identity Services",
                  "Tier 2 Technician", "Senior Incident Response & Change Manager"):
        assert classify(title) != "other", title
    assert classify("Distinguished Technologist, AI/ML") == "tech"
    assert classify("Cybersecurity Engineer - Incident Response") == "tech"  # not demoted by "incident response"
    assert classify("Tier 2 IT Technician") == "tech"
    assert classify("Quality control specialist for AI/ ML with Danish language") == "other"  # AI-training gigs
    for title in ("Facilities Operations Technician III - MEP", "Head Coach, Volleyball", "Spanish Interpreter"):
        assert classify_job(title, "Python, SQL, AWS, Kubernetes and machine learning.") == "other", title


def test_a_business_title_is_kept_by_its_description_only_for_data_work():
    tools = "Our teams use Salesforce, Tableau and AWS cloud services; cybersecurity matters to us."
    data_work = "You will build Python and SQL models with machine learning on our data pipelines."
    for title in ("Financial Analyst", "Partner Sales Manager, Microsoft", "Recruiting Coordinator",
                  "Sr Associate, Total Rewards"):
        assert classify_job(title, tools) == "other", title
        assert classify_job(title, data_work) == "edge", title
    assert classify_job("Business Operations Analyst", tools) == "edge"  # not a business-function title: as before
    assert classify_job("Senior Security Risk & Compliance Analyst", tools) == "edge"  # names IT work
    assert classify_job("Salesforce Administrator", "") == "tech"


def test_data_center_trades_are_not_it_but_running_one_is():
    for title in ("Senior Cost Manager / Quantity Surveyor - Data Center Construction", "Data Center Logistics Associate",
                  "Field Service Technician HVAC - Data Center", "Project Manager - Data Center Construction",
                  "Lead Principal Data Center Facilities Development Manager", "Data Center Mechanical Engineer",
                  "Data Center HVAC Technician", "Thermal Mechanical Engineer - Data Center Bay Area",
                  "Onsite Safety Professional - Data Center Construction"):
        assert classify(title) == "other", title
    for title in ("Data Center Technician", "Data Center Operations Engineer", "Data Center Network Engineer",
                  "Data Center Infrastructure Engineer", "Sr. Electrical Engineer, Data Center Engineering"):
        assert classify(title) != "other", title


def test_care_and_trade_techs_billers_and_welding_inspectors_are_not_it():
    # 2026-12-19 board review: titles that let hospital, pediatric and engineering-inspection boards in as IT.
    for title in ("PATIENT SAFETY TECH - FLOAT", "ER TECH", "Rad Tech - Midcity", "Line Tech", "Shipping Tech",
                  "CSS Technician, Full-Time", "MEDICAL LAB SCIENTIST II", "Laboratory Scientist/MLS/CLS/MT",
                  "Medical Biller and Coder - Experienced", "Special Inspector - AWS CWI/ICC Welding",
                  "Data Center Energy Manager"):
        assert classify(title) == "other", title
    for title in ("Senior Tech Lead", "AWS Cloud Engineer", "HTML/CSS Developer", "Data Center Technician",
                  "Senior IT Tech", "Lab Data Scientist"):
        assert classify(title) == "tech", title
    assert classify("Software Development Director") != "other"


def test_feed_read_of_2026_12_19_non_it_titles():
    for title in ("Liquid Product Manager - Texoma", "Gasoline Roller Engineer - (Seasonal)",
                  "Injury Prevention Data Abstractor", "Warranty Resolution Specialist - Largo, FL", "Systems Assembler"):
        assert classify(title) == "other", title
    assert classify("Product Manager") != "other"
    assert classify("Data Engineer") == "tech"


def test_network_and_hardware_technicians_could_be_it_by_title():
    """2026-12-19: these were kept only by their descriptions, so a title-only relabel hid them."""
    for title in ("Network Support Technician", "Network Deploy Technician , Global Network Delivery",
                  "Network Install Technician", "Hardware Lab Technician", "InfraDelivery Technician"):
        assert classify(title) != "other", title
    for title in ("Installation Technician", "Pharmacy Technician"):
        assert classify(title) == "other", title


def test_feed_audit_titles_of_2026_12_19():
    """Recruiters hiring for IT, banking associates covering IT, warehouse mechatronics techs, sales and event roles."""
    for title in ("IT Recruiter", "Recruiter - Sales, IT & Support Functions",
                  "Campus Recruiting - 2027 Investment Banking Summer Associate - Healthcare Services & IT",
                  "Mechatronics & Robotics Technician", "Outside Sales Representative - Digital Marketing",
                  "Event Planner, Analyst", "Equity Research Senior Associate", "Sr. Analyst, Commercial Finance",
                  "Earned Value Analyst & Scheduler", "Digital Sales Coordinator", "Southwest Airlines Data Entry Jobs"):
        assert classify(title) == "other", title
    for title in ("IT Audit Manager", "Recruiting Systems Analyst", "Software Engineer, Recruiting Platform",
                  "Digital Sales Engineer", "Robotics Technician", "Robotics Software Engineer"):
        assert classify(title) != "other", title


def test_youth_programming_and_fleet_techs_are_not_it():
    # HiringThing's first scan (2026-12-20): event/youth "programming" and vehicle fleet techs.
    assert classify("Youth Programming Coordinator") == "other"
    assert classify("Fleet Tech") == "other"
    assert classify("Computer Programming Instructor") != "other"
    assert classify("Programming Coordinator") != "other"


def test_st_cloud_is_a_city_and_camp_programmers_are_not_it():
    for title in ("Brand Ambassador - St. Cloud, FL", "Nurse - St Cloud Hospital", "Sales Associate - Saint Cloud",
                  "Therapeutic Recreation Programmer (Variable Hour)",
                  "Educational Programming and Marketing Coordinator (part-time)"):
        assert classify(title) == "other", title
    assert classify("Cloud Engineer - St. Cloud, MN") == "tech"
    assert classify("IT Technician - St. Cloud") == "tech"


def test_feed_read_titles_of_2026_12_20():
    for title in ["SYEP Job Developer, Career Ready SYEP", "Senior Underwriter, Cyber", "AVP Cyber Claims",
                  "Maintenance & Engineering Manager", "Learning Experience Developer",
                  "Engineering (Non IT) and Research - Reliability Engineer",
                  "UX: CDL-A Home Daily Driver – 2 Days Off Weekly"]:
        assert classify(title) == "other", title
    for title in ["Software Engineer - Underwriting Platform", "Linux Kernel Driver Developer",
                  "Senior Data Engineer, Claims Platform", "Learning Experience Platform Engineer"]:
        assert classify(title) != "other", title


def test_maintenance_and_engineering_rule_is_only_the_plant_managers_title():
    assert classify("Mgr, Maintenance & Engineering") == "other"
    assert classify("Software Engineer – SOMES Satellite Operations, Maintenance & Engineering") == "tech"
    assert classify("Product Lead, AI Underwriter (P&C)") != "other"


def test_cypress_the_place_is_not_the_testing_tool():
    assert classify("Urgent Care Nurse Practitioner (FNP) $75/hr Cypress, TX") == "other"
    assert classify("Store Manager - Cypress Creek") == "other"
    assert classify("QA Engineer (Cypress, Playwright)") == "tech"
    assert classify("Cypress Automation Engineer") == "tech"


def test_checkup_of_2026_12_20_titles():
    from app.pipeline.tech_roles import classify, ruled_out
    for t in ["MRA Coder", "Finance Manager, AWS Infrastructure", "Energy Procurement Manager, AWS Energy Team",
              "Forward Deployed Creative", "Assistant Designer Dresses", "Associate Designer [Swim]", "Plumbing Designer",
              "Food System & Safety Agent", "Fire Systems Technician", "Research Technician (Phlebotomist)",
              "Marine Mammal System Assistant", "Tactical Fuel Systems Specialist", "I&E Designer",
              "Customer Service Technician", "EV Technician", "QA Technician 3rd Shift", "Warehouse Associate"]:
        assert classify(t) == "other", t
        assert ruled_out(t), t
    for t in ["Silicon Validation Engineer", "System Validation Engineer", "Senior Manager Enterprise Network",
              "Lead IA/Security Specialist", "Digital Security Specialist", "Cyberspace Exercise Planner",
              "Windows Server Administrator", "Jira Administrator", "Datadog Administrator", "Qualys Administrator",
              "Network Manager", "Performance Tester", "QA/Test Manager", "Technology Risk Analyst",
              "Entra ID Specialist", "Production Engineer IaaS", "Principal TPM", "IS Technician III",
              "Warehouse Management Systems Analyst", "WMS Developer - Warehouse"]:
        assert classify(t) == "tech", t
        assert not ruled_out(t), t
    assert classify("Production Engineer") != "tech"  # a plant's
    assert classify("TPM Coordinator") != "tech"  # total productive maintenance


def test_description_look_needs_more_than_boilerplate():
    from app.pipeline.tech_roles import classify_job
    assert classify_job("Shift Supervisor", "You will be at the helm of our store. We value software development "
                        "partners and our culture.") == "other"
    assert classify_job("Manager, Development", "Manage donor records in Salesforce and report in Tableau.") == "other"
    assert classify_job("Investment Risk Manager", "Some Python a plus.") == "other"
    assert classify_job("Analyst", "Build data pipelines in Python and SQL on AWS.") == "edge"


def test_a_title_naming_code_work_beats_a_business_word_but_not_recruiting():
    from app.pipeline.tech_roles import classify
    assert classify("Vice President - Java Lead for Investment Banking Advisory Technology") == "tech"
    assert classify("Food Safety Data Intelligence Data Governance Specialist") == "tech"
    for t in ["Python Recruiter", "Technical IT Recruiter", "Barista - Java House"]:
        assert classify(t) == "other", t


def test_placeholder_postings_are_not_it_jobs():
    from app.pipeline.tech_roles import classify
    for t in ["Join our growing talent community by providing us your information", "Employee Referral - Future Opportunities",
              "AMERICAS - Primary Template", "Flo's Global Application Question Test Job", "Create Your Own",
              "General Application - Software Engineering"]:
        assert classify(t) == "other", t
    assert classify("Template Engineer") != "other"


def test_first_live_ai_feed_audit_titles():
    from app.pipeline.tech_roles import classify
    for t in ["ED Tech - Days", "Central Support Tech- ED Mental Heath (FT Nights)", "Experienced Lab Analyst",
              "Scientist 1 - Asbestos Analyst", "Materials Analyst", "Associate Scientist I - Organic Spectroscopy",
              "Environmental Staff Scientist", "Senior Collision Repair Planner / Back-End Estimator (OEM Research)",
              "Procurement Engineer Sr Stf - E5", "Lead Generation Specialist - Customer Development"]:
        assert classify(t) == "other", t
    for t in ["Data Scientist", "Cost Estimator Software Developer", "Laboratory Information Systems Analyst"]:
        assert classify(t) != "other", t


def test_placeholder_rule_holds_after_the_description_look_and_spares_template_admins():
    from app.pipeline.tech_roles import classify, classify_job
    d = "Build services in Python and Java on AWS with Kubernetes."
    assert classify_job("Software Engineer, Java (Future Opportunities)", d) == "other"
    assert classify_job("Data Science Analyst III - DSC103 - TEMPLATE (Gabby)", d) == "other"
    assert classify("EPIC Software Developer & Template Admin") == "tech"


def test_librarians_are_not_it_but_systems_librarians_are_kept():
    from app.pipeline.tech_roles import classify
    assert classify("Research Librarian") == "other"
    assert classify("Systems Librarian") != "other"


def test_university_teaching_posts_and_work_study_jobs_are_not_it():
    for t in ("Assistant Professor of Computer Science", "Adjunct Faculty, Cybersecurity & Digital Forensics",
              "Computer Science AI Adjunct Faculty", "NFWS - OIT Service Desk (26/27)", "Student Tech - Link",
              "OIT Student Desktop Technician Assistant", "Lecturer in Data Science", "Work Study - Tech Psychology"):
        assert classify(t) == "other", t
    for t in ("Student Information Systems Analyst", "Faculty Systems Administrator", "Registrar Senior Systems Analyst",
              "Computer Programming Instructor", "Student Intern - Data Scientist/Engineering", "Student Signal and Power Integrity Engineer"):
        assert classify(t) != "other", t


def test_teaching_posts_are_not_rescued_by_a_technical_description():
    from app.pipeline.tech_roles import classify_job
    text = "Teach courses in Python, SQL, machine learning and cloud computing; supervise AWS and Kubernetes labs."
    assert classify_job("Assistant Professor - AI in Agriculture", text) == "other"
    assert classify_job("NFWS - OIT Service Desk", text) == "other"
    assert classify_job("Student Researcher, BS/MS, Winter-Summer 2027", text) != "other"  # open to any student


def test_a_discipline_in_brackets_after_engineer_is_not_it():
    # 2026-12-22, NY State Jobs writes the discipline after the title.
    for t in ("Professional Engineer 1 (Civil/Transportation) - (NY HELPS) - Region 8",
              "Assistant Engineer (Mechanical) (NY HELPS) - VID 230647", "Assistant Engineer (Civil/Structural)",
              "Plant Utilities Engineer 1 (NY HELPS)", "Health Systems Specialist 1 (Funeral Directing)"):
        assert classify(t) == "other", t
    for t in ("Software Engineer (Backend)", "Engineer (Software)", "Senior Software Engineer II (Mechanical Simulation)",
              "Professional Engineer 1 (Electrical) (NY HELPS)"):
        assert classify(t) != "other", t


def test_lawyers_are_not_it_whatever_field_they_cover():
    # 2026-12-23 AI feed audit: Harvey's "Senior Cybersecurity Counsel" was labelled IT
    for t in ["Senior Cybersecurity Counsel", "AI Counsel", "Paralegal, IT Contracts", "Privacy Attorney, Cloud"]:
        assert classify(t) == "other", t
    assert classify("Legal Engineer") != "other"
    assert classify("Counseling Software Engineer") != "other"


def test_university_teaching_and_office_titles_of_cornerstone_and_pageup_sites_are_not_it():
    for title in ("Instructor in Information Technology", "Clinical Instructor, Computer Aided Design Drafting",
                  "TPT - Computer Science (FA26-SU27)", "Tutor Module 5: Information Technology (Metro)",
                  "The Wesley and Joy Daniels Endowed Chair in Software Engineering",
                  "Open Rank UNMCCC Cancer Computational Biology & Bioinformatics",
                  "Computer-Aided Transcriber (Continuous)", "Executive Assistant-Analytics, Strategy, and Research",
                  "Development Director for Talbot Embedded", "Open Rank Tenure Line Position in Computer Science",
                  "School of Medicine-Open Rank-Digital Pathology/Informatics", "Coordinator, Programming and Marketing (FT)",
                  "Math and Computer Science Learning Specialist (Part-time)",
                  "26-27 AY Teaching Associate (TA) - Computer Science", "2026-27 Graduate Assistant 12 month - Computer Science",
                  "Computer Science 4410 Grader", "Computer Science RSCA - ISA", "Dean, College of Engineering and Computer Science"):
        assert classify(title) == "other", title
        if "Instructor" in title or "Tutor" in title or "TPT" in title or "Endowed" in title:  # never rescued
            assert classify_job(title, "Python, SQL, AWS, machine learning, CI/CD pipelines.") == "other", title
    for title in ("Senior Embedded Software Engineer", "AWS Technical Instructor", "IT Instructor",
                  "Programmer Analyst I (FT)", "Instructional Technology Specialist", "Software Engineer - Embedded",
                  "Machine Learning Specialist", "Principal AI Engineer - AI Tutor",
                  "BI Developer – Open Rank (Senior / Principal)", "Development Director - IT Project Manager",
                  "Regional Director of Technical Support", "DEAN | FLUOR System Administrator Officer"):
        assert classify(title) == "tech", title
    assert classify("Software Development Director") != "other"


def test_isolved_site_titles_of_2026_12_24_that_are_not_it():
    for t in ("Behavioral Health Technician (BHT) - Youth Day Programming (Glendale)", "Child Meal Programming Coordinator",
              "PHP Counselor", "Oasis Coder and Quality Assurance - Home Health", "Beverage Mart Clerk - Baker Cypress",
              "Plasma Table Programmer / Operator", "Press Brake Programmer + Operator", "CAM Programmer", "BAS Programmer",
              "Fire Alarm Systems Programmer", "CABINET VISION AND ALPHACAM PROGRAMMER", "CAD/Programming Drafting Professional",
              "Internship- Content Distribution & Programming", "Computer Science Teacher",
              "Low Voltage Technician III/IV - Data Center (Cat6 Terminations)", "Warranty & Technical Support Representative",
              "Family Integration Specialist", "Community Support Specialist (CSS) - Behavioral Health",
              "AI Content Solutions Executive (Hunter + Closer)",
              "Project Manager / Senior Project Manager - API Manufacturing", "LINE COOK AT AI COMPANY SOMA, SF",
              "NC Programmer (Siemens NX CAM) - Project"):
        assert classify(t) == "other", t
    for t in ("PHP Developer", "Cypress Automation Engineer", "Behavioral Health Data Analyst", "CAM Software Engineer",
              "Senior Software Engineer, Day Trading Platform", "Content Programming Engineer", "IT / Low Voltage Technician / Supervisor", "IT Low Voltage Technician", "API Developer", "Machine Learning Engineer, Instructor Models", "Senior API Manufacturing Systems Engineer", "Cook County IT Analyst"):
        assert classify(t) != "other", t


def test_a_tech_campus_and_life_drawing_models_are_not_it():
    from app.pipeline.tech_roles import classify
    assert classify("Part-Time Little Caesars Team Member (Flexible Schedule | Ozarks Tech Campus)") == "other"
    assert classify("Life Drawing Models") == "other"
    assert classify("Machine Learning Engineer, Foundation Models") != "other"


def test_crawl_batch_of_2026_12_26_billing_coders_building_controls_store_names_and_lab_aides():
    for t in ("Dental Coder (Onsite)", "HIM Coder II", "Claims Compliance Specialty Coder",
              "Building Automation System (BAS) Application Engineer II", "Bakery Clerk - 082 Cypress (ages 16-17)",
              "Checker - 082 Cypress (ages 16-17)", "Computer Lab Assistant - NVC - req14480 - T"):
        assert classify(t) == "other", t
    for t in ("Coder II", "Cypress Automation Engineer", "QA Engineer - Cypress",
              "Senior Software Engineer (Cypress, Playwright)", "Building Automation Software Engineer"):
        assert classify(t) != "other", t


def test_paycom_crawl_titles_of_2026_12_27_that_are_not_it():
    for t in ["Data Center Cleaning Technician I", "Level II Digital Radiographer", "Enrichment Programming Teacher P/T",
              "Adaptive Programming Coordinator", "Residential Technician (Full Time)- CSS", "Community Support Specialist (CSS)",
              "ProFee / Outpatient Cardiac Coder (PRN)", "API Inspector", "SLOT TECH II - FULL TIME",
              "Business, Computer, & Engineering Teacher 2027-2028"]:
        assert classify(t) == "other", t
    for t in ["Data Center Technician I", "API Developer", "Senior API Engineer", "Revenue Cycle Systems Analyst",
              "Computer Science Instructor", "Teaching Assistant, Data Science"]:
        assert classify(t) != "other", t


def test_data_center_construction_titles_of_2027_01_02_are_not_it():
    # Turner Construction's data center builds: virtual design & construction, project executives, electrical
    # project engineers; data center technicians, operations and network engineers stay IT.
    for t in ("Traveling VDC Manager -MSG- Data Center", "Traveling Electrical Project Engineer - MSG -Data Center",
              "Data Center Project Executive - Augusta", "Vice President of Data Centers - Construction",
              "Virtual Design and Construction Coordinator"):
        assert classify(t) == "other", t
    for t in ("Data Center Technician", "Data Center Operations Manager", "Data Center Network Engineer",
              "IT Project Executive"):
        assert classify(t) == "tech", t
    assert classify("Technical Project Executive (RAN & RF)") != "other"  # telecom networks
