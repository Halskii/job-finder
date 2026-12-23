"""A person's own answers about technologies, skills and the things postings commonly require: `experience.yaml` in their folder
(data/users/<id>/experience.yaml; the project folder for the single-user `run`).

The profile lists skills in three rough groups. This sheet is finer: one line per technology, marked with the years used at work,
`yes`, `some` or `no`, plus answers to requirements such as a clearance, a degree or travel. Scoring reads it with the profile
(scorer.SYSTEM says how), so a posting that asks for "3+ years of Kubernetes" or "an active Secret clearance" is judged on what the
person actually said, not on what a resume line can be stretched to mean.

Only answered lines are sent to the model. A blank line means "not answered": for that item the scorer falls back to the profile.
Nothing here is ever written by the program except `make` (a new sheet for a person who has none)."""
from __future__ import annotations

from pathlib import Path

import yaml

FILE = "experience.yaml"
NO = {"no", "n", "none", "never", "false", "0"}
SOME = {"some", "s", "familiar", "exposure", "learning", "basic", "a little"}
YES = {"yes", "y", "true", "used", "professional", "pro"}

# The sheet a new person starts from: {section: [items]}. Add a line of your own anywhere; the names are only labels the model reads.
SKILLS = {
    "Languages": ["Java", "Python", "JavaScript", "TypeScript", "C", "C++", "C#", "Go", "Rust", "Kotlin", "Swift", "Scala", "Ruby", "PHP", "R",
                  "SQL", "Bash / shell scripting", "PowerShell", "MATLAB", "Perl"],
    "Backend and APIs": ["Spring Boot", "Spring Security", "Spring Cloud", "Hibernate / JPA", "Node.js", "Express", "NestJS", "FastAPI", "Flask", "Django",
                         ".NET / ASP.NET Core", "Ruby on Rails", "REST API design", "GraphQL", "gRPC", "Microservices", "Event-driven architecture",
                         "OAuth2 / OpenID Connect", "SSO / SAML", "WebSockets", "Apache Tomcat", "Maven", "Gradle"],
    "Frontend and mobile": ["Angular", "React", "Next.js", "Vue", "Svelte", "HTML / CSS", "Tailwind CSS", "Redux / state management", "RxJS",
                            "Webpack / Vite", "Accessibility (WCAG)", "React Native", "Android (native)", "iOS (native)", "Flutter"],
    "Databases and storage": ["PostgreSQL", "MySQL", "Oracle Database", "SQL Server", "MongoDB", "Redis", "DynamoDB", "Cassandra", "Elasticsearch / OpenSearch",
                              "Snowflake", "BigQuery", "Redshift", "SQLite", "Database schema design", "Query tuning", "Vector databases (Pinecone, pgvector, ...)"],
    "Cloud": ["Azure", "AWS", "Google Cloud", "Azure App Service / Functions", "Azure Kubernetes Service (AKS)", "AWS Lambda", "AWS EC2 / ECS / EKS",
              "AWS S3", "Serverless", "Cloud networking (VPC / VNet)", "IAM / identity and access", "Cloud cost management"],
    "DevOps, platform and SRE": ["Docker", "Kubernetes", "OpenShift", "Helm", "Terraform", "Ansible", "Pulumi", "CloudFormation / Bicep", "GitHub Actions",
                                 "Azure DevOps", "GitLab CI", "Jenkins", "Argo CD / GitOps", "CI/CD pipeline design", "Linux administration",
                                 "Prometheus", "Grafana", "Datadog", "Splunk", "OpenTelemetry", "ELK stack", "Incident response / on-call",
                                 "SLOs and error budgets", "Nginx / load balancing", "Service mesh (Istio, Linkerd)"],
    "AI and LLM": ["OpenAI API", "Anthropic Claude API", "Azure OpenAI", "AWS Bedrock", "LLM application development", "Prompt engineering",
                   "Agentic AI / tool-using agents", "Model Context Protocol (MCP)", "RAG (retrieval-augmented generation)", "Embeddings / semantic search",
                   "LangChain", "LangGraph", "LlamaIndex", "LLM evaluation / evals", "Fine-tuning models", "Hugging Face", "Claude Code", "GitHub Copilot"],
    "Machine learning and data science": ["PyTorch", "TensorFlow", "Keras", "scikit-learn", "Pandas", "NumPy", "OpenCV", "Jupyter", "MLflow",
                                          "Model training", "Model deployment / serving", "MLOps", "Feature engineering", "Statistics / experimentation (A/B tests)",
                                          "NLP", "Computer vision"],
    "Data engineering": ["Databricks", "Apache Spark", "Kafka", "Airflow", "dbt", "ETL / data pipelines", "Data modeling / warehousing", "Delta Lake",
                         "Stream processing (Flink, Kinesis)", "Tableau", "Power BI"],
    "Testing and quality": ["JUnit", "Mockito", "pytest", "Jest", "Jasmine / Karma", "Cypress", "Playwright", "Selenium", "Postman / API testing",
                            "Test-driven development", "Load / performance testing", "SonarQube / static analysis"],
    "Security": ["Secure coding (OWASP Top 10)", "Secrets management (Key Vault, Vault)", "Vulnerability scanning", "Threat modeling", "Penetration testing",
                 "Encryption / PKI", "HIPAA", "SOC 2", "PCI DSS", "FedRAMP / NIST 800-53", "Risk assessment / compliance work"],
    "Embedded and systems": ["Embedded C / firmware", "RTOS", "Microcontrollers", "CAN bus / automotive protocols", "Linux kernel / drivers", "Networking (TCP/IP)",
                             "Multithreading / concurrency", "Performance tuning"],
    "Ways of working": ["Agile / Scrum", "Jira", "Git", "Code review", "Technical documentation", "System design", "Mentoring other engineers",
                        "Leading a project or small team", "Working directly with business users or customers", "Production support",
                        "Working with offshore / global teams"],
    "Industries": ["Automotive", "Supply chain / logistics", "Manufacturing", "Healthcare", "Financial services / banking", "Insurance", "Retail / e-commerce",
                   "Government / public sector", "Defense / aerospace", "Cybersecurity", "Energy / utilities", "Education", "Gaming", "Telecommunications"],
}
# What postings ask for besides skills: (key, the comment shown beside it).
REQUIREMENTS = [
    ("us_citizen", "yes / no"),
    ("work_authorization", "in words, for example: U.S. citizen, no sponsorship needed"),
    ("security_clearance_held", "none / Public Trust / Secret / Top Secret / TS-SCI (one you hold NOW)"),
    ("clearance_held_in_the_past", "no, or which one and when it lapsed"),
    ("willing_to_obtain_clearance", "yes / no"),
    ("willing_to_take_polygraph", "yes / no"),
    ("highest_degree", "for example: B.S. Computer Science"),
    ("degree_field_is_technical", "yes / no (computer science, engineering, math or similar)"),
    ("years_professional_software", "a number: paid, full-time software work"),
    ("certifications_held", "a list, for example: [AZ-900, Security+]"),
    ("certifications_in_progress", "a list"),
    ("willing_to_relocate", "yes / no / where"),
    ("onsite_ok", "yes / no: five days a week in an office"),
    ("hybrid_ok", "yes / no"),
    ("remote_ok", "yes / no"),
    ("travel_percent_ok", "a number: the most travel you accept"),
    ("on_call_rotation_ok", "yes / no"),
    ("nights_or_weekends_ok", "yes / no"),
    ("shift_work_ok", "yes / no"),
    ("background_check_ok", "yes / no"),
    ("drug_test_ok", "yes / no"),
    ("valid_drivers_license", "yes / no"),
    ("can_lift_or_do_physical_work", "yes / no (some field, lab and plant roles ask)"),
    ("languages_spoken", "a list, for example: [English]"),
    ("contract_or_temp_ok", "yes / no"),
    ("earliest_start", "a date or 'immediately'"),
]
HEADER = """# experience.yaml: your own answers about technologies and job requirements. Scoring reads this with your profile.
#
# HOW TO MARK A LINE (type after the colon):
#   a number   years you have used it AT WORK (0.5 = six months)
#   yes        used at work, years not given
#   some       coursework, personal projects, or only briefly at work
#   no         never used
#   (blank)    not answered: the scorer falls back to your profile for that item
#
# Add a line of your own anywhere (any technology a posting might ask for). Delete lines you do not care about.
# After you change this file, score again so the jobs you see use it:  python main.py rescore --user <your id or email> --all
"""


def path(home: Path) -> Path:
    return Path(home) / FILE


def _key(name: str) -> str:
    """A YAML key that is always read back as the same text (C#, .NET, names with a colon or slash)."""
    plain = name.replace(" ", "").replace("/", "").replace(".", "").replace("-", "").replace("(", "").replace(")", "").replace(",", "").replace("+", "x")
    return name if plain.isalnum() and not name[0].isdigit() and name.lower() not in NO | YES | {"null", "on", "off"} else '"' + name.replace('"', "'") + '"'


def _value(value) -> str:
    if value is None or value == "":
        return ""
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join('"' + str(v).replace('"', "'") + '"' for v in value) + "]"
    text = str(value)
    return text if text.lower() in NO | SOME | YES else '"' + text.replace('"', "'") + '"'


def template(skills: dict | None = None, requirements: dict | None = None, notes: str = "", extra_header: str = "") -> str:
    """The text of a sheet: every item of SKILLS and REQUIREMENTS, with the given answers filled in ({name: answer}) and the rest left blank.
    An answer for a skill that is not in SKILLS goes under "Other"."""
    skills, requirements = dict(skills or {}), dict(requirements or {})
    lines = [HEADER.rstrip("\n")] + ([extra_header.rstrip("\n")] if extra_header else []) + ["", "skills:"]
    listed = {item for items in SKILLS.values() for item in items}
    sections = dict(SKILLS)
    other = [name for name in skills if name not in listed]
    if other:
        sections["Other"] = other
    for section, items in sections.items():
        lines.append(f"  {_key(section)}:")
        width = max(len(_key(i)) for i in items) + 1
        for item in items:
            lines.append(f"    {(_key(item) + ':').ljust(width)} {_value(skills.get(item))}".rstrip())
    lines += ["", "# What postings ask for besides skills. Blank = not answered.", "requirements:"]
    width = max(len(k) for k, _ in REQUIREMENTS) + 1
    for key, hint in REQUIREMENTS:
        lines.append(f"  {(key + ':').ljust(width)} {_value(requirements.get(key)).ljust(34)} # {hint}".rstrip())
    for key, value in requirements.items():
        if key not in dict(REQUIREMENTS):
            lines.append(f"  {(key + ':').ljust(width)} {_value(value)}")
    lines += ["", "# Anything else the scorer should know, in your own words (a constraint, a strength a resume does not show).",
              "notes: " + ('"' + notes.replace('"', "'") + '"' if notes else '""'), ""]
    return "\n".join(lines)


def make(home: Path) -> Path:
    """Write a blank sheet for a person who has none. An existing sheet is never touched."""
    target = path(home)
    if not target.exists():
        target.write_text(template(), encoding="utf-8")
    return target


def load(home: Path) -> dict:
    """The sheet as it is written, or {} when there is none or it cannot be read (a broken sheet must never stop scoring)."""
    try:
        data = yaml.safe_load(path(home).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def problem(home: Path) -> str | None:
    """Why the sheet cannot be read, in words, or None when it is fine or absent."""
    target = path(home)
    if not target.exists():
        return None
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as ex:
        return f"{target} could not be opened: {ex}"
    except yaml.YAMLError as ex:
        mark = getattr(ex, "problem_mark", None)
        return f"{target} has a formatting mistake" + (f" near line {mark.line + 1}" if mark else "") + f": {getattr(ex, 'problem', ex)}"
    return None if data is None or isinstance(data, dict) else f"{target} is not laid out as `skills:` / `requirements:` sections"


def mark(value) -> tuple[str, float | str | None] | None:
    """What one answer means: ("years", n), ("yes", None), ("some", None), ("no", None), ("text", words), or None when it was left blank."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if value is True:
        return ("yes", None)
    if value is False:
        return ("no", None)
    if isinstance(value, (int, float)):
        return ("no", None) if value <= 0 else ("years", float(value))
    text = str(value).strip()
    low = text.lower()
    if low in NO:
        return ("no", None)
    if low in SOME:
        return ("some", None)
    if low in YES:
        return ("yes", None)
    try:
        number = float(low.replace("years", "").replace("year", "").replace("yrs", "").replace("yr", "").replace("+", "").strip())
        return ("no", None) if number <= 0 else ("years", number)
    except ValueError:
        return ("text", text[:120])


def _items(skills) -> list[tuple[str, object]]:
    """Every (name, answer) in the skills part, whether it is grouped in sections or one flat list."""
    out = []
    for name, value in (skills or {}).items() if isinstance(skills, dict) else []:
        if isinstance(value, dict):
            out += [(str(k), v) for k, v in value.items()]
        else:
            out.append((str(name), value))
    return out


def summary(home: Path) -> dict | None:
    """What scoring is told: only the answered lines, grouped by what the answer means. None when there is no sheet or nothing is answered."""
    data = load(home)
    years, yes, some, no, other = {}, [], [], [], {}
    for name, value in _items(data.get("skills")):
        kind = mark(value)
        if kind is None:
            continue
        if kind[0] == "years":
            years[name] = int(kind[1]) if kind[1] == int(kind[1]) else kind[1]
        elif kind[0] == "text":
            other[name] = kind[1]
        else:
            {"yes": yes, "some": some, "no": no}[kind[0]].append(name)
    reqs = {}
    for key, value in (data.get("requirements") or {}).items() if isinstance(data.get("requirements"), dict) else []:
        if value is None or value == "" or value == []:
            continue
        reqs[str(key)] = "yes" if value is True else "no" if value is False else value
    notes = str(data.get("notes") or "").strip()
    out = {}
    if years:
        out["years_used_at_work"] = years
    if yes:
        out["used_at_work_years_not_given"] = yes
    if some:
        out["some_exposure_only"] = some
    if no:
        out["no_experience"] = no
    if other:
        out["in_their_words"] = other
    if reqs:
        out["requirements"] = reqs
    if notes:
        out["notes"] = notes[:1500]
    return out or None


def attach(profile: dict, home: Path) -> dict:
    """The profile as scoring should see it: a copy with the sheet's answers under "experience_sheet". The profile itself, the one that is
    saved and that tailoring reads, is never changed. Without a sheet the same profile comes back."""
    sheet = summary(home)
    return {**profile, "experience_sheet": sheet} if sheet and isinstance(profile, dict) else profile


def counts(home: Path) -> dict:
    """How much of the sheet is answered: {"answered", "blank", "requirements"}."""
    data = load(home)
    items = _items(data.get("skills"))
    answered = sum(1 for _, v in items if mark(v) is not None)
    reqs = data.get("requirements") if isinstance(data.get("requirements"), dict) else {}
    return {"answered": answered, "blank": len(items) - answered, "requirements": sum(1 for v in reqs.values() if v not in (None, "", []))}
