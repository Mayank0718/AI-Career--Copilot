import io
import os
import re
import json
from datetime import datetime
from functools import wraps

import fitz
import requests

try:
    import google.generativeai as genai
except ImportError:
    genai = None

from dotenv import load_dotenv
from flask import (
    Flask,
    render_template,
    request,
    send_file,
    redirect,
    url_for,
    session,
    flash,
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph
from reportlab.lib.styles import getSampleStyleSheet

# -------------------------------
# Flask & Database Configuration
# -------------------------------

def get_writable_dir(name):
    if os.getenv("VERCEL"):
        target = os.path.join("/tmp", name)
    elif os.access(os.getcwd(), os.W_OK):
        target = os.path.join(os.getcwd(), name)
    else:
        target = os.path.join("/tmp", name)

    os.makedirs(target, exist_ok=True)
    return target


load_dotenv()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "change-this-in-production-secret-key")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB max upload

# Uses /tmp on Vercel serverless runtime, local instance/ folder on Windows PC
if os.getenv("VERCEL"):
    default_db = "sqlite:////tmp/career_copilot.db"
else:
    default_db = "sqlite:///" + os.path.join(get_writable_dir("instance"), "career_copilot.db")

db_url = os.getenv("DATABASE_URL", default_db)
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", get_writable_dir("uploads"))
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

db = SQLAlchemy(app)

# -------------------------------
# Database Models
# -------------------------------

class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    analyses = db.relationship(
        "ResumeAnalysis",
        backref="user",
        lazy=True,
        cascade="all, delete-orphan"
    )


class ResumeAnalysis(db.Model):
    __tablename__ = "resume_analyses"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    resume_text = db.Column(db.Text, nullable=False)
    ats_score = db.Column(db.Integer, default=0)
    analysis_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


with app.app_context():
    db.create_all()

# -------------------------------
# Gemini API Setup
# -------------------------------

API_KEY = os.getenv("GEMINI_API_KEY")
model = None

if API_KEY and genai is not None:
    genai.configure(api_key=API_KEY)
    model = genai.GenerativeModel("gemini-2.5-flash")


def ask_gemini(prompt):
    if model is None:
        print("Gemini API key is missing. Set GEMINI_API_KEY in your environment.")
        return None

    try:
        response = model.generate_content(prompt)
        return response.text
    except Exception as e:
        print("Gemini Error:", e)
        return None


# -------------------------------
# Auth Helpers & Context Processor
# -------------------------------

def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return db.session.get(User, user_id)


def get_latest_user_analysis(user_id):
    return (
        ResumeAnalysis.query
        .filter_by(user_id=user_id)
        .order_by(ResumeAnalysis.created_at.desc())
        .first()
    )


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not get_current_user():
            flash("Please log in or create a free account to continue.", "info")
            return redirect(url_for("login", next=request.path))
        return view_func(*args, **kwargs)
    return wrapped


@app.context_processor
def inject_user_context():
    user = get_current_user()
    latest = get_latest_user_analysis(user.id) if user else None
    return {
        "current_user": user,
        "has_resume": latest is not None,
        "active_resume_name": latest.filename if latest else None,
        "active_ats_score": latest.ats_score if latest else None,
    }


# -------------------------------
# Authentication Routes
# -------------------------------

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if get_current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not full_name or not email or len(password) < 6:
            flash("Enter your name, valid email, and a password of at least 6 characters.", "error")
            return render_template("signup.html")

        if User.query.filter_by(email=email).first():
            flash("An account with this email already exists. Please log in.", "error")
            return redirect(url_for("login"))

        new_user = User(
            full_name=full_name,
            email=email,
            password_hash=generate_password_hash(password),
        )
        db.session.add(new_user)
        db.session.commit()

        session["user_id"] = new_user.id
        flash(f"Welcome aboard, {new_user.full_name}!", "success")
        return redirect(url_for("dashboard"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email).first()
        if not user or not check_password_hash(user.password_hash, password):
            flash("Invalid email or password. Please try again.", "error")
            return render_template("login.html")

        session["user_id"] = user.id
        next_url = request.args.get("next") or url_for("dashboard")
        return redirect(next_url)

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("home"))


# -------------------------------
# Live Jobs Feed Helper
# -------------------------------

def fetch_live_jobs(query="", location="India"):
    search_term = query or "Software Engineer"
    rapid_api_key = os.getenv("RAPIDAPI_KEY")
    live_jobs = []

    if rapid_api_key:
        try:
            resp = requests.get(
                "https://jsearch.p.rapidapi.com/search",
                headers={
                    "X-RapidAPI-Key": rapid_api_key,
                    "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
                },
                params={
                    "query": f"{search_term} in {location}",
                    "page": "1",
                    "num_pages": "1",
                },
                timeout=8,
            )
            if resp.status_code == 200:
                for item in resp.json().get("data", [])[:12]:
                    skills_raw = item.get("job_required_skills") or ["Python", "SQL", "REST API", "Git"]
                    title_lower = item.get("job_title", "").lower()
                    is_junior = "intern" in title_lower or "junior" in title_lower
                    live_jobs.append({
                        "title": item.get("job_title", "Software Engineer"),
                        "company": item.get("employer_name", "Tech Company"),
                        "location": item.get("job_city") or ("Remote" if item.get("job_is_remote") else location),
                        "salary": "Competitive / Disclosed on Apply",
                        "experience_level": "0" if is_junior else "1",
                        "experience_label": "Fresher / Early Career" if is_junior else "1 – 3 Years",
                        "posted": "Live Opening",
                        "skills": skills_raw[:6],
                        "description": (item.get("job_description") or "")[:900] + "...",
                        "apply_url": item.get("job_apply_link", "https://www.linkedin.com/jobs/")
                    })
        except Exception as e:
            print("JSearch API Error:", e)

    if not live_jobs:
        try:
            resp = requests.get(
                "https://remotive.com/api/remote-jobs",
                params={"category": "software-dev", "search": query, "limit": 8},
                timeout=6,
            )
            if resp.status_code == 200:
                for item in resp.json().get("jobs", [])[:8]:
                    tags = item.get("tags") or ["Python", "JavaScript", "REST API", "Git"]
                    clean_desc = re.sub(r"<[^>]+>", " ", item.get("description") or "")
                    clean_desc = re.sub(r"\s+", " ", clean_desc).strip()[:850] + "..."
                    title_lower = item.get("title", "").lower()
                    is_junior = any(k in title_lower for k in ["junior", "intern", "graduate"])
                    live_jobs.append({
                        "title": item.get("title", "Software Developer"),
                        "company": item.get("company_name", "Hiring Team"),
                        "location": f"Remote ({item.get('candidate_required_location', 'Worldwide')})",
                        "salary": item.get("salary") or "Competitive Package",
                        "experience_level": "0" if is_junior else "1",
                        "experience_label": "Fresher / Junior" if is_junior else "Full-Time Role",
                        "posted": "Live API Feed",
                        "skills": [t.title() for t in tags[:5]],
                        "description": clean_desc,
                        "apply_url": item.get("url", "https://remotive.com")
                    })
        except Exception as e:
            print("Remotive API Error:", e)

    curated_india = [
        {
            "title": "Junior Python & Flask Backend Developer",
            "company": "RazorpayX Tech",
            "location": "Bengaluru / Hybrid",
            "salary": "₹6.5 – ₹9.5 LPA",
            "experience_level": "0",
            "experience_label": "0 – 1 Years (Fresher)",
            "posted": "2 days ago",
            "skills": ["Python", "Flask", "MySQL", "REST API", "Git"],
            "description": "Build scalable REST APIs, database schemas, and authentication services using Python, Flask, and MySQL. Ideal for strong final-year graduates and early-career backend engineers.",
            "apply_url": "https://www.linkedin.com/jobs/"
        },
        {
            "title": "AI / ML & Python Engineer Intern",
            "company": "Krutrim AI Labs",
            "location": "Pune / Hybrid",
            "salary": "₹35,000 / month",
            "experience_level": "0",
            "experience_label": "Fresher / Intern",
            "posted": "Just now",
            "skills": ["Python", "LLM APIs", "Prompt Engineering", "Flask", "SQL"],
            "description": "Work with LLM pipelines, document parsing, and evaluation workflows to ship production AI copilots for enterprise users.",
            "apply_url": "https://www.linkedin.com/jobs/"
        },
        {
            "title": "Software Development Engineer - I (Backend)",
            "company": "PhonePe",
            "location": "Pune / Onsite",
            "salary": "₹12.0 – ₹16.0 LPA",
            "experience_level": "1",
            "experience_label": "1 – 3 Years",
            "posted": "3 days ago",
            "skills": ["Java", "Python", "MySQL", "System Design", "Docker"],
            "description": "Design resilient high-throughput payment services, optimize relational queries, and collaborate across product engineering squads.",
            "apply_url": "https://www.linkedin.com/jobs/"
        }
    ]

    return curated_india + live_jobs


# -------------------------------
# Core Page Routes
# -------------------------------

@app.route("/")
def home():
    return render_template("index.html")


@app.route("/dashboard")
@login_required
def dashboard():
    user = get_current_user()
    history = (
        ResumeAnalysis.query
        .filter_by(user_id=user.id)
        .order_by(ResumeAnalysis.created_at.desc())
        .limit(5)
        .all()
    )
    return render_template("dashboard.html", history=history)


@app.route("/interview")
@login_required
def interview():
    return redirect(url_for("mock_interview"))


@app.route("/find-jobs")
@login_required
def find_jobs():
    user = get_current_user()
    latest = get_latest_user_analysis(user.id)
    query = request.args.get("q", "").strip()
    resume_text = (latest.resume_text if latest else "").lower()

    jobs = fetch_live_jobs(query=query)

    for job in jobs:
        if resume_text:
            matched = [s for s in job["skills"] if s.lower() in resume_text]
            missing = [s for s in job["skills"] if s.lower() not in resume_text]
            score = int(55 + (len(matched) / max(len(job["skills"]), 1)) * 42)
        else:
            matched = job["skills"][:3]
            missing = job["skills"][3:]
            score = 84

        job["matched_skills"] = matched
        job["missing_skills"] = missing
        job["match_score"] = min(score, 98)

    jobs.sort(key=lambda x: x["match_score"], reverse=True)
    return render_template("find_jobs.html", jobs=jobs, query=query)


# -------------------------------
# PDF Parsing & Resume Analysis
# -------------------------------

def extract_text(pdf_path):
    text = ""
    pdf = fitz.open(pdf_path)
    for page in pdf:
        text += page.get_text()
    pdf.close()
    return text


def get_default_analysis():
    return {
        "ats_score": 0,
        "summary": "Gemini API is busy. Please try again.",
        "strengths": [],
        "missing_skills": [],
        "technical_skills": [],
        "career_suggestions": [],
        "job_roles": [],
        "interview_questions": []
    }


def normalize_list_items(items):
    if not isinstance(items, list):
        return []

    clean_items = []
    for item in items:
        if isinstance(item, dict):
            text = " ".join(
                f"{key}: {value}" for key, value in item.items()
                if value is not None and value != ""
            )
            clean_items.append(text if text else str(item))
        elif isinstance(item, list):
            clean_items.extend(normalize_list_items(item))
        elif item is not None:
            clean_items.append(str(item))
    return clean_items


def analyze_resume(resume_text):
    prompt = f"""
You are an expert ATS Resume Analyzer.

Analyze the following candidate resume objectively for software/engineering roles.
Return ONLY valid JSON.

Format:
{{
  "ats_score": 0,
  "summary": "",
  "strengths": [],
  "missing_skills": [],
  "technical_skills": [],
  "career_suggestions": [],
  "job_roles": [],
  "interview_questions": []
}}

Resume:

{resume_text}
"""

    text = ask_gemini(prompt)

    if text is None:
        return get_default_analysis()

    text = text.strip().replace("```json", "").replace("```", "").strip()

    try:
        analysis = json.loads(text)
        if not isinstance(analysis, dict):
            return get_default_analysis()

        for key in [
            "strengths",
            "missing_skills",
            "technical_skills",
            "career_suggestions",
            "job_roles",
            "interview_questions"
        ]:
            analysis[key] = normalize_list_items(analysis.get(key, []))

        if not isinstance(analysis.get("summary", ""), str):
            analysis["summary"] = str(analysis.get("summary", ""))

        return analysis

    except Exception:
        return get_default_analysis()


@app.route("/upload", methods=["POST"])
@login_required
def upload():
    user = get_current_user()

    if "resume" not in request.files:
        flash("No file uploaded.", "error")
        return redirect(url_for("dashboard"))

    file = request.files["resume"]

    if file.filename == "":
        flash("Please select a PDF resume.", "error")
        return redirect(url_for("dashboard"))

    if not file.filename.lower().endswith(".pdf"):
        flash("Only PDF files are supported.", "error")
        return redirect(url_for("dashboard"))

    safe_name = secure_filename(file.filename)
    unique_disk_name = f"user_{user.id}_{int(datetime.utcnow().timestamp())}_{safe_name}"
    filepath = os.path.join(app.config["UPLOAD_FOLDER"], unique_disk_name)
    file.save(filepath)

    resume_text = extract_text(filepath)
    if os.path.exists(filepath):
        os.remove(filepath)

    analysis = analyze_resume(resume_text)
    ats_score = int(analysis.get("ats_score", 0) or 0)

    record = ResumeAnalysis(
        user_id=user.id,
        filename=safe_name,
        resume_text=resume_text,
        ats_score=ats_score,
        analysis_json=json.dumps(analysis),
    )
    db.session.add(record)
    db.session.commit()

    return render_template(
        "result.html",
        analysis_id=record.id,
        filename=safe_name,
        ats_score=ats_score,
        summary=analysis.get("summary", ""),
        strengths=analysis.get("strengths", []),
        missing_skills=analysis.get("missing_skills", []),
        technical_skills=analysis.get("technical_skills", []),
        career_suggestions=analysis.get("career_suggestions", []),
        job_roles=analysis.get("job_roles", []),
        interview_questions=analysis.get("interview_questions", [])
    )


@app.route("/result/<int:analysis_id>")
@login_required
def view_result(analysis_id):
    user = get_current_user()
    record = ResumeAnalysis.query.filter_by(id=analysis_id, user_id=user.id).first_or_404()
    analysis = json.loads(record.analysis_json)

    return render_template(
        "result.html",
        analysis_id=record.id,
        filename=record.filename,
        ats_score=record.ats_score,
        summary=analysis.get("summary", ""),
        strengths=analysis.get("strengths", []),
        missing_skills=analysis.get("missing_skills", []),
        technical_skills=analysis.get("technical_skills", []),
        career_suggestions=analysis.get("career_suggestions", []),
        job_roles=analysis.get("job_roles", []),
        interview_questions=analysis.get("interview_questions", [])
    )


def build_pdf_buffer(filename, analysis):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()
    story = []

    story.append(Paragraph("<b>AI Career Copilot Report</b>", styles["Title"]))
    story.append(Paragraph(f"<b>Resume:</b> {filename}", styles["Heading2"]))
    story.append(Paragraph("<br/>", styles["Normal"]))
    story.append(Paragraph(f"<b>ATS Score:</b> {analysis.get('ats_score')}%", styles["BodyText"]))
    story.append(Paragraph("<br/>", styles["Normal"]))

    story.append(Paragraph("<b>Professional Summary</b>", styles["Heading2"]))
    story.append(Paragraph(str(analysis.get("summary", "")), styles["BodyText"]))
    story.append(Paragraph("<br/>", styles["Normal"]))

    sections = [
        ("Strengths", "strengths"),
        ("Missing Skills", "missing_skills"),
        ("Technical Skills", "technical_skills"),
        ("Career Suggestions", "career_suggestions"),
        ("Best Job Roles", "job_roles"),
        ("Interview Questions", "interview_questions"),
    ]

    for heading, key in sections:
        story.append(Paragraph(f"<b>{heading}</b>", styles["Heading2"]))
        for item in normalize_list_items(analysis.get(key, [])):
            story.append(Paragraph("• " + str(item), styles["BodyText"]))
        story.append(Paragraph("<br/>", styles["Normal"]))

    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route("/download")
@app.route("/download/<int:analysis_id>")
@login_required
def download(analysis_id=None):
    user = get_current_user()
    if analysis_id:
        record = ResumeAnalysis.query.filter_by(id=analysis_id, user_id=user.id).first_or_404()
    else:
        record = get_latest_user_analysis(user.id)

    if not record:
        flash("No report available yet. Please upload a resume first.", "info")
        return redirect(url_for("dashboard"))

    analysis = json.loads(record.analysis_json)
    pdf_buffer = build_pdf_buffer(record.filename, analysis)

    return send_file(
        pdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"ATS_Report_{record.filename}"
    )


# -------------------------------
# AI Career Tools (User-Isolated)
# -------------------------------

@app.route("/job-match", methods=["GET", "POST"])
@login_required
def job_match():
    user = get_current_user()
    latest = get_latest_user_analysis(user.id)
    result = None
    job_description = ""

    if request.method == "POST":
        job_description = request.form.get("job_description", "")

        if not latest:
            flash("Please upload a resume first so we can compare it to the JD.", "error")
            return redirect(url_for("dashboard"))

        prompt = f"""
You are an expert ATS and career matching system.

Compare the candidate's resume with the given job description.

Return ONLY valid JSON in exactly this format:

{{
  "match_score": 0,
  "matching_skills": [],
  "missing_skills": [],
  "keyword_gaps": [],
  "matched_keywords": [],
  "important_keywords": [],
  "keyword_coverage": 0,
  "role_fit": "",
  "suggestions": []
}}

CANDIDATE RESUME:

{latest.resume_text}

JOB DESCRIPTION:

{job_description}
"""

        text = ask_gemini(prompt)

        if text is None:
            result = {
                "match_score": 0,
                "matching_skills": [],
                "missing_skills": [],
                "keyword_gaps": [],
                "role_fit": "Gemini API is busy. Please try again.",
                "suggestions": []
            }
        else:
            text = text.strip().replace("```json", "").replace("```", "").strip()
            try:
                result = json.loads(text)
            except Exception as e:
                print("Job Match JSON Error:", e)
                result = {
                    "match_score": 0,
                    "matching_skills": [],
                    "missing_skills": [],
                    "keyword_gaps": [],
                    "role_fit": "Unable to process AI response.",
                    "suggestions": []
                }

    return render_template(
        "job_match.html",
        result=result,
        job_description=job_description
    )


@app.route("/chat", methods=["GET", "POST"])
@login_required
def chat():
    user = get_current_user()
    latest = get_latest_user_analysis(user.id)
    resume_context = latest.resume_text if latest else "No resume uploaded yet."

    answer = ""
    question = ""

    if request.method == "POST":
        question = request.form.get("question", "").strip()

        prompt = f"""
You are an AI Career Coach helping {user.full_name}.

Candidate Resume:
{resume_context}

User Question:
{question}

Answer concisely, practically, and professionally.
"""

        answer = ask_gemini(prompt)
        if answer is None:
            answer = "⚠️ Gemini API is busy. Please try again after a minute."

    return render_template(
        "chat.html",
        question=question,
        answer=answer
    )


@app.route("/mock-interview", methods=["GET", "POST"])
@login_required
def mock_interview():
    user = get_current_user()
    latest = get_latest_user_analysis(user.id)
    resume_context = latest.resume_text if latest else "No resume uploaded yet."

    feedback = ""
    question = request.args.get("q") or "Tell me about yourself and your strongest technical project."

    if request.method == "POST":
        answer = request.form.get("answer", "").strip()
        question = request.form.get("question", question)

        prompt = f"""
You are a Senior Technical Interviewer interviewing {user.full_name}.

Candidate Resume:
{resume_context}

Interview Question:
{question}

Candidate Answer:
{answer}

Evaluate the answer in this structured format:

⭐ Overall Score : /10

👍 Strengths

❌ Weaknesses

💡 Better Sample Answer

➡ Next Interview Question
"""

        feedback = ask_gemini(prompt)
        if feedback is None:
            feedback = "⚠️ Gemini API is busy. Please try again after a minute."

    return render_template(
        "mock_interview.html",
        question=question,
        feedback=feedback
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug_mode = os.getenv("FLASK_DEBUG", "true").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug_mode)