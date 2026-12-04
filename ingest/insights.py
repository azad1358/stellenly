"""Daily job-quality pass: embeddings -> similar jobs -> peer statistics -> hints.

For every active job:
  1. embed title + description (small open model, cached between runs),
  2. find the most similar jobs at other companies ("peers"),
  3. compare salary, German requirement, visa and experience with the peers,
  4. turn rules + comparisons into short hints for the job card,
  5. optionally ask an LLM to double-check salaries that look like data errors.
Results go to jobs.insights via set_job_insights().

    python ingest/insights.py              # needs SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY
    python ingest/insights.py --dry-run    # read-only (anon key is enough), prints a summary

Optional LLM check (any OpenAI-compatible API; see llm_client.py for retries and defaults):
    LLM_API_KEY=...  [LLM_MODEL=...]  [LLM_API_URL=...]  [LLM_MAX_JOBS=150]  [LLM_PAUSE=6]
    A Google AI Studio key ("AIza…") uses Gemini automatically; otherwise Groq.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import requests

sys.path.insert(0, str(Path(__file__).parent))
import llm_client  # noqa: E402
import llm_facts  # noqa: E402
import prompts  # noqa: E402
from skills import canonical_skill, extract_skills  # noqa: E402

CACHE = Path(__file__).parent / ".cache"
MODEL = "BAAI/bge-small-en-v1.5"
EMBED_VERSION = 2     # bump when the text that gets embedded changes (rebuilds the cache)
SKILLS_VERSION = 2    # bump when skills.py changes (re-extracts skills for all jobs)
TITLE_WEIGHT = 0.6    # job = 0.6 * title + 0.4 * description, so the role matters more than boilerplate
PEERS = 30            # similar jobs used for German / visa / experience stats
SALARY_PEERS = 15     # similar jobs *with a salary* used for salary stats
MIN_SALARY_PEERS = 8  # fewer than this: "not enough data to compare"
MIN_SIM = 0.75        # cosine similarity below this is not a "similar job" (tuned on live data)
MIN_SALARY_SIM = 0.72 # a bit looser for salary peers: only ~15% of jobs list a salary


# ---------------------------------------------------------------- Supabase
def _env(name: str) -> str:
    return os.environ[name].rstrip("/") if name == "SUPABASE_URL" else os.environ[name]


def _key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_ANON_KEY"]


def rest(path: str, params: dict, headers: dict | None = None) -> list[dict]:
    key = _key()
    r = requests.get(f"{_env('SUPABASE_URL')}/rest/v1/{path}", params=params, timeout=60,
                     headers={"apikey": key, "Authorization": f"Bearer {key}", **(headers or {})})
    r.raise_for_status()
    return r.json()


WRITE_BATCH = 100  # insights are ~1 KB per job; 500 per statement could pass the API's 8 s statement timeout


def write_insights(rows: list[dict], name: str = "set_job_insights") -> int:
    """One batch through `name` (set_job_insights or set_job_facts); on a statement timeout, halve it and try again."""
    try:
        return int(rpc(name, {"payload": rows}) or 0)
    except RuntimeError as err:
        if "57014" not in str(err) or len(rows) == 1:
            raise
        half = len(rows) // 2
        print(f"  timeout writing {len(rows)} jobs, retrying as {half} + {len(rows) - half}")
        return write_insights(rows[:half], name) + write_insights(rows[half:], name)


def rpc(name: str, body: dict) -> str:
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    r = requests.post(f"{_env('SUPABASE_URL')}/rest/v1/rpc/{name}", data=json.dumps(body), timeout=120,
                      headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    if r.status_code >= 300:
        raise RuntimeError(f"{name} failed: {r.status_code} {r.text[:300]}")
    return r.text


COLS = ("id,title,company,city,seniority,salary_min,salary_max,years_experience,german_level,"
        "visa_sponsorship,relocation,is_agency,repost_count,first_seen_at,source,db_ai:insights->ai,db_skills:insights->skills")


def fetch_active() -> list[dict]:
    out, start = [], 0
    while True:
        batch = rest("jobs", {"select": COLS, "is_active": "eq.true", "order": "id"},
                     {"Range": f"{start}-{start + 999}"})
        out += batch
        if len(batch) < 1000:
            return out
        start += 1000


def fetch_opens(days: int = 14) -> collections.Counter:
    """Popup opens per job in the last `days` days (job_daily_stats: anonymous totals per job and day)."""
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    opens, start = collections.Counter(), 0
    while True:
        batch = rest("job_daily_stats", {"select": "job_id,opens", "day": f"gte.{since}", "order": "job_id,day"},
                     {"Range": f"{start}-{start + 999}"})
        for r in batch:
            opens[r["job_id"]] += r["opens"]
        if len(batch) < 1000:
            return opens
        start += 1000


def fetch_texts(ids: list[str]) -> dict[str, str]:
    out = {}
    for i in range(0, len(ids), 80):
        chunk = ids[i:i + 80]
        quoted = ",".join('"' + x.replace('"', "") + '"' for x in chunk)
        for r in rest("jobs", {"select": "id,description", "id": f"in.({quoted})"}):
            out[r["id"]] = r.get("description") or ""
    return out


# ---------------------------------------------------------------- embeddings (cached)
def load_cache() -> tuple[dict[str, np.ndarray], dict]:
    vecs, meta = {}, {}
    if (CACHE / f"embeddings-v{EMBED_VERSION}.npz").exists():
        z = np.load(CACHE / f"embeddings-v{EMBED_VERSION}.npz", allow_pickle=False)
        vecs = dict(zip(z["ids"].tolist(), z["vecs"]))
    if (CACHE / "meta.json").exists():
        meta = json.loads((CACHE / "meta.json").read_text(encoding="utf-8"))
    return vecs, meta


def restore_ai(jobs: list[dict], meta: dict) -> int:
    """The database keeps every AI analysis (jobs.insights.ai); the Actions cache can be evicted. Put the saved
    analyses back into meta so a lost cache never sends the same posting to the LLM twice."""
    restored = 0
    for j in jobs:
        ai, skills = j.pop("db_ai", None), j.pop("db_skills", None)
        m = meta.setdefault(j["id"], {})
        if ai and "ai" not in m:
            # With an analysis, insights.skills are the LLM's skills (plus the peer share "p", recomputed each run).
            m["ai"] = {**ai, "skills": [{k: s[k] for k in ("n", "w", "r") if k in s} for s in skills or []]}
            restored += 1
    return restored


def save_cache(vecs: dict[str, np.ndarray], meta: dict, keep: set[str]) -> None:
    CACHE.mkdir(exist_ok=True)
    ids = [i for i in vecs if i in keep]
    np.savez_compressed(CACHE / f"embeddings-v{EMBED_VERSION}.npz", ids=np.array(ids),
                        vecs=np.stack([vecs[i] for i in ids]).astype(np.float16) if ids else np.zeros((0, 384)))
    meta = {i: m for i, m in meta.items() if i in keep}
    (CACHE / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


# Must address the applicant ("send your CV via WhatsApp", "contact us on Telegram"); product
# descriptions and anti-scam notices ("we will never contact you via WhatsApp") don't count.
_CONTACT = (r"\b(apply|send (your|us|me)|submit your|contact (us|me)|message (us|me)|reach (us|me)|"
            r"text (us|me)|write (to )?(us|me))\b[^.\n]{0,40}")
_NEGATION = re.compile(r"\b(never|not|don't|do not|won't|will not|no one|nobody)\b", re.I)
_SCAM = [
    (_CONTACT + r"\bwhats\s?app\b", "asks you to apply via WhatsApp"),
    (_CONTACT + r"\btelegram\b", "asks you to apply via Telegram"),
    (r"[\w.+-]+@(gmail|yahoo|hotmail|outlook|gmx|web)\.(com|de)\b", "uses a free email address instead of a company one"),
    (r"\b(registration|training|starter|application|onboarding)\s+(fee|deposit)\b|\byou (will )?(need to|must) pay\b",
     "asks applicants to pay a fee or deposit"),
    (r"\b(crypto|forex)\s+(trading|signals)\b", "is about crypto/forex trading"),
    (r"\bno experience (needed|required)\b.{0,80}(€|eur)\s?\d", "promises high pay with no experience"),
]


def scam_signals(text: str) -> list[str]:
    out = []
    for pat, label in _SCAM:
        for m in re.finditer(pat, text, re.I):
            line_start = max(text.rfind("\n", 0, m.start()), text.rfind(".", 0, m.start())) + 1
            context = text[max(0, line_start - 60):m.start()]  # this sentence + the heading before it
            if not _NEGATION.search(context + m.group(0)):
                out.append(label)
                break
    return out


def embed_missing(jobs: list[dict], vecs: dict, meta: dict) -> int:
    """Embed new jobs, and (re)extract text features — scam signals, skills — where they are missing or outdated."""
    missing = {j["id"] for j in jobs if j["id"] not in vecs}
    todo = [j["id"] for j in jobs if j["id"] in missing or meta.get(j["id"], {}).get("sv") != SKILLS_VERSION]
    if not todo:
        return 0
    model = None
    if missing:
        from fastembed import TextEmbedding  # imported lazily: heavy
        model = TextEmbedding(MODEL, cache_dir=str(CACHE / "models"))
    by_id = {j["id"]: j for j in jobs}
    for i in range(0, len(todo), 256):
        chunk = todo[i:i + 256]
        texts = fetch_texts(chunk)
        new = [x for x in chunk if x in missing]
        if new:
            titles = list(model.embed([by_id[x]["title"] for x in new], batch_size=64))
            bodies = list(model.embed([texts.get(x, "")[:1500] or by_id[x]["title"] for x in new], batch_size=64))
            for x, t, b in zip(new, titles, bodies):
                v = TITLE_WEIGHT * t / np.linalg.norm(t) + (1 - TITLE_WEIGHT) * b / np.linalg.norm(b)
                vecs[x] = (v / np.linalg.norm(v)).astype(np.float16)
        for x in chunk:
            m = meta.setdefault(x, {})
            m["scam"] = scam_signals(texts.get(x, ""))
            m["skills"] = extract_skills(by_id[x]["title"], texts.get(x, ""), company=by_id[x]["company"])
            m["sv"] = SKILLS_VERSION
        print(f"  processed {min(i + 256, len(todo))}/{len(todo)} ({len(new)} embedded)")
    return len(missing)


# ---------------------------------------------------------------- optional LLM job analysis
def llm_analyze(jobs: list[dict], meta: dict) -> int:
    """Per job, an LLM reads the posting once: summary, tasks, ranked skills — and the facts the rules can get
    wrong (German level, salary, visa, relocation), each checked against a quote from the text (llm_facts.py)."""
    if not os.environ.get("LLM_API_KEY"):
        return 0
    store = llm_facts.load()
    todo = [j for j in jobs if ("ai" not in meta.get(j["id"], {}) or j["id"] not in store)
            and j.get("source") != "amazon"]  # title only: no posting text to read
    # The free quota covers a few hundred jobs a day; the rest waits for the next run, in this order:
    # newest day first (what visitors see most), then jobs visitors opened in the last 14 days, then the most
    # uncertain (German "not mentioned" by the rules, or a salary the rules found).
    opens = fetch_opens() if todo else {}
    todo.sort(key=lambda j: ((j.get("first_seen_at") or "")[:10], opens.get(j["id"], 0),
                             j["german_level"] == "not_mentioned", bool(j.get("salary_min"))), reverse=True)
    waiting = len(todo)
    print(f"LLM: {waiting} jobs waiting for an AI analysis")
    todo = todo[:int(os.environ.get("LLM_MAX_JOBS", 150))]
    texts = fetch_texts([j["id"] for j in todo]) if todo else {}
    print(f"LLM: analysing up to {len(todo)} jobs with {llm_client._model()}")
    done, fails = 0, 0
    for j in todo:
        text = texts.get(j["id"], "")
        ans = _ask(prompts.get("job_analysis", title=j["title"], company=j["company"], text=text[:llm_facts.TEXT_LIMIT]), j["id"], fails)
        if ans == "stop":
            break
        if ans is None:
            fails += 1
            continue
        fails = 0
        skills = []
        for s in ans.get("skills") or []:
            name = str(s.get("name") or "").strip()[:40]
            if name:
                imp = min(5, max(1, int(s.get("importance") or 3)))
                skills.append({"n": canonical_skill(name), "w": round(imp / 5, 2), "r": int(bool(s.get("required", True)))})
        meta.setdefault(j["id"], {})["ai"] = {
            "summary": str(ans.get("summary") or "")[:400],
            "tasks": [str(t)[:140] for t in (ans.get("tasks") or [])][:5],
            "flags": [str(t)[:160] for t in (ans.get("red_flags") or [])][:3],
            "skills": sorted(skills, key=lambda s: -s["w"])[:10],
        }
        store[j["id"]] = llm_facts.verify(ans, text, j["seniority"])
        done += 1
    print(f"LLM: {waiting - done} jobs still waiting for the next run")
    return done


def _ask(prompt: str, job_id: str, fails: int):
    """One LLM call with the client's retries. Returns the answer, None (skip this job) or "stop" (end the run)."""
    try:
        return llm_client.chat_json(prompt)
    except llm_client.LLMQuotaExhausted:
        print("  LLM daily quota used up; the remaining jobs wait for the next run")
    except llm_client.LLMConfigError as e:
        print(f"  ! LLM switched off for this run: {e}")
    except llm_client.LLMUnavailable:
        print(f"  LLM still busy after retries; skipping {job_id}")
        if fails + 1 < 3:
            return None
        print("  3 jobs in a row failed; the rest waits for the next run")
    return "stop"


# ---------------------------------------------------------------- peers + hints
def mid_salary(j: dict) -> float | None:
    if not j.get("salary_min"):
        return None
    return (j["salary_min"] + (j.get("salary_max") or j["salary_min"])) / 2


def eur(n: float) -> str:
    return f"€{round(n / 1000)}k"


SENIORITY_GROUP = {"intern": "entry", "junior": "entry", "mid": "mid", "senior": "senior", "lead": "senior"}
STUDENT_TITLE = re.compile(r"\b(intern|internship|praktikum|praktikant|werkstudent|working student|trainee|"
                           r"ausbildung|apprentice|thesis|abschlussarbeit)\b", re.I)


def norm_title(t: str) -> str:
    t = re.sub(r"\((?:[mwfdx]\s*/\s*){1,3}[mwfdx]\)|\(all genders\)", " ", t.lower())
    return " ".join(re.findall(r"[a-z0-9]+", t))


def compute(jobs: list[dict], vecs: dict, meta: dict) -> dict[str, dict]:
    n = len(jobs)
    E = np.stack([vecs[j["id"]].astype(np.float32) for j in jobs])
    company = np.array([j["company"].strip().lower() for j in jobs])
    group = np.array([SENIORITY_GROUP.get(j["seniority"], "") for j in jobs])
    sal = np.array([mid_salary(j) or np.nan for j in jobs])
    implausible = np.array([(j["seniority"] == "intern" and (j["salary_min"] or 0) > 60000) or (j["salary_min"] or 0) > 300000
                            for j in jobs])
    sal[implausible] = np.nan  # parsing mistakes in old rows must not skew the comparisons
    has_sal = ~np.isnan(sal)
    german_req = np.array([j["german_level"] == "required" for j in jobs])
    no_german = np.array([j["german_level"] in ("not_required", "nice_to_have") for j in jobs])
    visa = np.array([bool(j["visa_sponsorship"]) for j in jobs])
    years = np.array([j["years_experience"] if j["years_experience"] is not None else np.nan for j in jobs], float)

    # Skills per job: the LLM's reading when available, otherwise the rule-based extraction.
    job_skills = [(meta.get(j["id"], {}).get("ai") or {}).get("skills") or meta.get(j["id"], {}).get("skills") or []
                  for j in jobs]
    skill_sets = [{s["n"] for s in sk} for sk in job_skills]

    # Same role posted in many cities (talent pools, agencies).
    spread = collections.defaultdict(set)
    for j in jobs:
        spread[(j["company"].lower(), norm_title(j["title"]))].add(j.get("city") or "")

    out = {}
    for start in range(0, n, 512):
        S = E[start:start + 512] @ E.T  # cosine similarity (vectors are normalised)
        for r in range(S.shape[0]):
            i = start + r
            j = jobs[i]
            s = S[r].copy()
            s[company == company[i]] = -1  # peers = other companies (and never itself)

            k = min(PEERS, n - 1)
            top = np.argpartition(-s, k)[:k] if k > 0 else np.array([], int)
            top = top[s[top] >= MIN_SIM]
            top = top[np.argsort(-s[top])]

            # Salary peers: similar jobs that list a salary, same seniority group if there are enough.
            cand = np.where(has_sal & (s >= MIN_SALARY_SIM))[0]
            if group[i] and (group[cand] == group[i]).sum() >= MIN_SALARY_PEERS:
                cand = cand[group[cand] == group[i]]
            cand = cand[np.argsort(-s[cand])][:SALARY_PEERS]

            peers = {"n": int(len(top))}
            if len(top):
                peers.update({"german_req": round(float(german_req[top].mean()), 2),
                              "no_german": round(float(no_german[top].mean()), 2),
                              "visa": round(float(visa[top].mean()), 2)})
                y = years[top][~np.isnan(years[top])]
                if len(y) >= 5:
                    peers["years"] = float(np.median(y))
            if len(cand) >= MIN_SALARY_PEERS:
                q = np.percentile(sal[cand], [25, 50, 75])
                peers["salary"] = {"n": int(len(cand)), "p25": int(q[0]), "p50": int(q[1]), "p75": int(q[2])}

            hints = make_hints(j, peers, sal[i], meta.get(j["id"], {}),
                               len(spread[(j["company"].lower(), norm_title(j["title"]))]))
            entry = {"peers": peers, "hints": hints, "similar": [jobs[k]["id"] for k in top[:8]]}

            # Skills, with how often similar jobs ask for the same skill ("p"), and skills
            # that similar jobs commonly ask for but this posting doesn't mention.
            if job_skills[i]:
                share = (lambda name: round(sum(name in skill_sets[k] for k in top) / len(top), 2)) if len(top) >= 5 \
                    else (lambda name: None)
                entry["skills"] = [{**s, "p": share(s["n"])} for s in job_skills[i]]
            if len(top) >= 5:
                counts = collections.Counter(name for k in top for name in skill_sets[k])
                entry["peer_skills"] = [{"n": name, "p": round(c / len(top), 2)} for name, c in counts.most_common(12)
                                        if name not in skill_sets[i] and c / len(top) >= 0.3][:5]
            ai = meta.get(j["id"], {}).get("ai")
            if ai:
                entry["ai"] = {k: ai[k] for k in ("summary", "tasks", "flags") if ai.get(k)}
            out[j["id"]] = entry
    return out


def make_hints(j: dict, peers: dict, salary: float, meta: dict, n_cities: int) -> list[dict]:
    """[{"l": warn|good|info, "s": short badge text, "t": full sentence, "k": code}]"""
    hints = []

    def add(level, code, short, text):
        hints.append({"l": level, "k": code, "s": short, "t": text})

    ps = peers.get("salary")
    student = j["seniority"] == "intern" or bool(STUDENT_TITLE.search(j["title"]))
    if not np.isnan(salary):
        rng = f"similar jobs pay {eur(ps['p25'])}–{eur(ps['p75'])}" if ps else None
        if student and salary > 70000:
            add("warn", "salary_error", "⚠ Check salary",
                f"{eur(salary)} is far above what internships and student jobs pay"
                f"{' (' + rng + ')' if rng else ''}. The figure is probably a parsing error or not a yearly salary.")
        elif j["seniority"] == "junior" and salary > 120000:
            add("warn", "salary_error", "⚠ Check salary",
                f"{eur(salary)} is very high for a junior role{' (' + rng + ')' if rng else ''}. Check the original posting.")
        elif ps and salary > ps["p50"] * 1.8:
            add("warn", "salary_high", "⚠ Unusually high pay",
                f"{eur(salary)} is far above similar jobs ({eur(ps['p25'])}–{eur(ps['p75'])}, median {eur(ps['p50'])}). "
                "It may include bonus or equity, or be a data error.")
        elif ps and salary < ps["p50"] * 0.55:
            add("warn", "salary_low", "⚠ Unusually low pay",
                f"{eur(salary)} is far below similar jobs (median {eur(ps['p50'])}). It may be part-time or monthly.")
        elif ps and salary >= ps["p75"]:
            add("good", "salary_top", "💶 Top 25% pay",
                f"Pays more than 75% of {ps['n']} similar jobs (median {eur(ps['p50'])}).")
        elif ps and salary <= ps["p25"]:
            add("info", "salary_bottom", "Below-average pay",
                f"Pays less than 75% of {ps['n']} similar jobs (median {eur(ps['p50'])}).")
        if j.get("salary_max") and j["salary_max"] > 2.5 * j["salary_min"]:
            add("info", "salary_wide", "Very wide range",
                f"The range {eur(j['salary_min'])}–{eur(j['salary_max'])} is very wide; the real offer may be at the low end.")

    yrs = j.get("years_experience")
    if yrs and (student or j["seniority"] == "junior") and yrs >= 5:
        add("warn", "experience_mismatch", "⚠ Experience vs level",
            f"Labelled as {'a student/intern' if student else 'junior'} role but asks for {yrs}+ years of experience.")
    elif yrs and peers.get("years") is not None and yrs >= peers["years"] + 4:
        add("info", "experience_high", "Asks more experience",
            f"Asks for {yrs}+ years; similar jobs usually ask for about {peers['years']:g}.")

    if peers.get("n", 0) >= 10:
        if j["german_level"] in ("not_required", "nice_to_have") and peers["german_req"] >= 0.5:
            add("good", "german_rare", "🇬🇧 Rare: no German",
                f"{round(peers['german_req'] * 100)}% of similar jobs require German — this one doesn't.")
        if j["visa_sponsorship"] and peers["visa"] < 0.1 and peers["n"] >= 15:
            add("good", "visa_rare", "🛂 Rare: visa support",
                f"Only {round(peers['visa'] * 100)}% of similar jobs mention visa sponsorship.")

    if n_cities >= 5:
        add("info", "many_cities", f"Posted in {n_cities} cities",
            f"The same role is listed in {n_cities} cities — often a talent pool or an agency rather than one open position.")
    for label in meta.get("scam", []):
        add("warn", "scam_signal", "⚠ Be careful", f"This posting {label}. Legitimate employers rarely do that.")

    llm = meta.get("llm")
    if llm and llm.get("note") and any(h["k"] in ("salary_error", "salary_high", "salary_low") for h in hints):
        add("info", "salary_check", "Salary checked", llm["note"])
    return hints


# ---------------------------------------------------------------- optional LLM salary check
def llm_check(jobs: list[dict], insights: dict, meta: dict, limit: int = 40) -> int:
    if not os.environ.get("LLM_API_KEY"):
        return 0
    todo = [j for j in jobs
            if any(h["k"] in ("salary_error", "salary_high", "salary_low") for h in insights[j["id"]]["hints"])
            and meta.get(j["id"], {}).get("llm", {}).get("for") != [j["salary_min"], j["salary_max"]]][:limit]
    texts = fetch_texts([j["id"] for j in todo]) if todo else {}
    done, fails = 0, 0
    for j in todo:
        text = texts.get(j["id"], "")
        snippets = " … ".join(m.group(0) for m in re.finditer(
            r"[^.\n]{0,160}(€|eur\b|euro|salary|gehalt|compensation|k\b|ote)[^.\n]{0,160}", text, re.I))[:1500]
        prompt = prompts.get("salary_check", title=j["title"], company=j["company"], salary_min=j["salary_min"],
                             salary_max=j.get("salary_max") or j["salary_min"], snippets=snippets or "(none found)")
        ans = _ask(prompt, j["id"], fails)
        if ans == "stop":
            break
        if ans is None:
            fails += 1
            continue
        fails = 0
        meta.setdefault(j["id"], {})["llm"] = {"for": [j["salary_min"], j["salary_max"]],
                                               "note": str(ans.get("note") or "")[:240], "answer": ans}
        done += 1
    return done


def apply_facts(jobs: list[dict]) -> list[dict]:
    """Use checked LLM facts for the comparisons, and return the corrections to write to the database.
    Only the "yes" answers (a quoted salary, visa or relocation offered): a "no" only counts if the LLM read the
    whole posting, and only the ingest has the text to tell (llm_facts.apply). Writing it here undid that every run."""
    store, out = llm_facts.load(), []
    for j in jobs:
        f = store.get(j["id"])
        if not f:
            continue
        fix = {"id": j["id"]}
        if "german" in f and llm_facts.german_wins(f["german"], j["german_level"]):
            fix["german_level"] = j["german_level"] = f["german"]
        if f.get("salary"):
            lo, hi = f["salary"]
            if (lo, hi) != (j.get("salary_min"), j.get("salary_max")):
                fix.update(salary_known=True, salary_min=lo, salary_max=hi)
                j["salary_min"], j["salary_max"] = lo, hi
        if f.get("visa") and not j.get("visa_sponsorship"):
            fix["visa_sponsorship"] = j["visa_sponsorship"] = True
        if f.get("reloc") and not j.get("relocation"):
            fix["relocation"] = j["relocation"] = True
        if len(fix) > 1:
            out.append(fix)
    return out


# ---------------------------------------------------------------- job map
def map_layout(jobs: list[dict], vecs: dict, k: int = 5) -> list[dict]:
    """A 3D position per job for the website's job map (UMAP of the embeddings: similar jobs lie close together),
    plus its k nearest jobs with their cosine similarity. Fixed seed, so the map stays similar between runs."""
    try:
        import umap  # heavy (numba): only this step needs it
    except ImportError:
        print("Job map: umap-learn not installed, skipped")
        return []
    ids = [j["id"] for j in jobs]
    if len(ids) < 50:
        return []
    E = np.stack([vecs[i] for i in ids]).astype("float32")
    E /= np.linalg.norm(E, axis=1, keepdims=True) + 1e-9
    xyz = umap.UMAP(n_components=3, n_neighbors=15, min_dist=0.08, metric="cosine", random_state=42).fit_transform(E)
    out = []
    for start in range(0, len(ids), 512):  # cosine similarity in blocks, to keep memory small
        S = E[start:start + 512] @ E.T
        for r, row in enumerate(S):
            i = start + r
            row[i] = -1  # not itself
            top = np.argpartition(-row, k)[:k]
            top = top[np.argsort(-row[top])]
            x, y, z = xyz[i]
            out.append({"id": ids[i], "x": round(float(x), 3), "y": round(float(y), 3), "z": round(float(z), 3),
                        "nn": [[ids[t], round(float(row[t]), 3)] for t in top]})
    return out


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="don't write to Supabase; print a summary")
    args = ap.parse_args()

    jobs = fetch_active()
    vecs, meta = load_cache()
    if restored := restore_ai(jobs, meta):
        print(f"Restored {restored} AI analyses from the database (not in the cache)")
    new = embed_missing(jobs, vecs, meta)
    jobs = [j for j in jobs if j["id"] in vecs]
    analysed = llm_analyze(jobs, meta)
    corrections = apply_facts(jobs)
    insights = compute(jobs, vecs, meta)
    if llm_check(jobs, insights, meta):
        insights = compute(jobs, vecs, meta)  # fold the LLM notes into the hints
    save_cache(vecs, meta, {j["id"] for j in jobs})
    if os.environ.get("LLM_API_KEY"):
        s = llm_client.stats
        print(f"LLM ({llm_client._model()}): analysed {analysed} jobs · {s['calls']} calls, "
              f"{s['retries']} retries, {s['failed']} gave up")

    counts = collections.Counter(h["k"] for v in insights.values() for h in v["hints"])
    with_salary_stats = sum("salary" in v["peers"] for v in insights.values())
    print(f"{len(jobs)} jobs, {new} newly embedded, {with_salary_stats} with salary comparison")
    print("Hints:", dict(counts.most_common()))

    layout = map_layout(jobs, vecs)
    if args.dry_run:
        out = CACHE / "insights_preview.json"
        out.write_text(json.dumps(insights, ensure_ascii=False, indent=1), encoding="utf-8")
        (CACHE / "job_map.json").write_text(json.dumps(layout), encoding="utf-8")  # build_site.py reads it locally
        print(f"Preview written to {out}, job map ({len(layout)} jobs) to {CACHE / 'job_map.json'}")
        return
    rows = [{"id": i, "insights": v} for i, v in insights.items()]
    written = sum(write_insights(rows[i:i + WRITE_BATCH]) for i in range(0, len(rows), WRITE_BATCH))
    print(f"Wrote insights for {written} jobs (unchanged ones are skipped)")
    if corrections:
        fixed = sum(write_insights(corrections[i:i + WRITE_BATCH], "set_job_facts")
                    for i in range(0, len(corrections), WRITE_BATCH))
        print(f"Corrected German level / salary / visa for {fixed} jobs (LLM, checked against quotes)")
    if layout:
        print(f"Job map: positions for {int(rpc('set_job_map', {'payload': layout}) or 0)} jobs")
    if os.environ.get("LLM_API_KEY"):
        llm_facts.save(llm_facts.load(), keep={j["id"] for j in jobs})


if __name__ == "__main__":
    sys.exit(main())
