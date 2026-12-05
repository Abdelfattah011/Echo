"""ECHO: start EVERYTHING locally with ONE command (no Docker needed).   Run from the project root:

    python run_all.py              # PostgreSQL (from .env) + migrations + benchmark data + API + dashboard (+ Ollama)
    python run_all.py --benchmark  # also re-run the benchmark and load it into PostgreSQL
    python run_all.py --full       # (with --benchmark) run the full benchmark instead of --quick
    python run_all.py --dbt        # also build the dbt silver/gold tables (needs dbt-postgres)
    python run_all.py --no-ollama  # skip Ollama (explanations use the deterministic text)
    python run_all.py --no-db      # skip PostgreSQL completely
    python run_all.py --no-pg-start  # do not try to start a local PostgreSQL (Windows service / Docker)
    python run_all.py --test       # first run the SQL analyzer tests (tests/test_analyzer.py)

Ollama time limits (so a slow local model never makes the dashboard wait for minutes):
    python run_all.py --ollama-timeout=20     # max seconds ONE explanation waits for Ollama   (default 20,
                                              #   or ECHO_LLM_TIMEOUT from .env). On timeout the deterministic
                                              #   explanation is shown instead.
    python run_all.py --ollama-tokens=350     # max length of an explanation (shorter = faster) (default 350,
                                              #   or ECHO_LLM_MAX_TOKENS)
    python run_all.py --pull-timeout=900      # stop 'ollama pull' after this many seconds     (default 900,
                                              #   or ECHO_OLLAMA_PULL_TIMEOUT)
    python run_all.py --ollama-start-timeout=20  # wait this long for 'ollama serve' to answer (default 20)
    python run_all.py --no-warmup  # do not pre-load the model into memory in the background

What it does, in order:
 1. PostgreSQL: normalises DATABASE_URL (localhost -> 127.0.0.1, avoids IPv6 "::1" refusals), starts a
    local PostgreSQL when it is down (Windows service, else Docker container "echo-pg"), waits for it,
    and creates the database if only the server exists.
 2. Applies db/migrations/*.sql (001..005), so "Save to benchmark" has its table.
 3. Builds echo_benchmark.duckdb and generated_cases.json when missing.
 4. Runs the benchmark and loads the result into PostgreSQL (first time, or with --benchmark).
 5. Starts Ollama only if it is not already running (keeps the model in memory for 30 minutes), pulls the model
    only if it is missing (with a time limit), warms the model up in the background, then starts
    the API (8000) and the dashboard (8501). A service that is already running and healthy is reused; a port
    held by some other program is reported. READY is printed only after both answer, and after the API is
    confirmed to expose POST /analyze (SQL analyzer). Ctrl+C stops what this script started.
"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

ARGS = set(sys.argv[1:])
procs, cleanups, problems = [], [], []
limits = {}  # process name -> time.time() deadline after which the watchdog stops it

API_URL = "http://127.0.0.1:8000"
DASHBOARD_URL = "http://127.0.0.1:8501"
OLLAMA_URL = "http://127.0.0.1:11434"  # 127.0.0.1, not "localhost": Ollama listens on IPv4 only
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DOCKER_PG_CONTAINER = "echo-pg"

# Ollama limits (every value can be changed on the command line or in .env)
DEFAULT_LLM_TIMEOUT = 20.0        # seconds one explanation may wait for Ollama before the fallback text is used
DEFAULT_LLM_MAX_TOKENS = 350      # a shorter answer is generated much faster on a CPU
DEFAULT_PULL_TIMEOUT = 900.0      # 'ollama pull' is stopped after this long
DEFAULT_START_TIMEOUT = 20.0      # how long to wait for 'ollama serve' to answer
KEEP_ALIVE = "30m"                # how long Ollama keeps the model in memory after the last request
WARMUP_LOAD_TIMEOUT = 180.0       # loading a model from disk for the first time can be slow


def say(message):
    print(f"[run_all] {message}", flush=True)


def warn(message):
    problems.append(message)
    say(f"WARNING: {message}")


def run(cmd, **kwargs):
    try:
        return subprocess.run(cmd, **kwargs).returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        say(f"could not run {cmd[0]}: {exc}")
        return False


def start(name, cmd, limit=None):
    """Start a background process. `limit` (seconds) makes the watchdog stop it when it runs longer."""
    say(f"starting {name}" + (f" (time limit {int(limit)} s)" if limit else ""))
    procs.append((name, subprocess.Popen(cmd)))
    if limit:
        limits[name] = time.time() + limit


def enforce_limits():
    """Stop every background process that outlived its time limit. Called from the main loop."""
    now = time.time()
    for name, proc in procs:
        deadline = limits.get(name)
        if deadline is None:
            continue
        if proc.poll() is not None:  # it finished by itself: nothing to enforce
            limits.pop(name, None)
            continue
        if now > deadline:
            limits.pop(name, None)
            try:
                proc.terminate()
            except OSError:
                pass
            warn(f"'{name}' was stopped because it ran longer than its time limit. "
                 "Run it by hand (or raise the limit) if you still need it.")


# ------------------------------------------------------------------ command-line / environment options
def option(name, default=None):
    """Value of `--name=VALUE` on the command line, else `default`."""
    prefix = f"--{name}="
    for arg in sys.argv[1:]:
        if arg.startswith(prefix):
            return arg[len(prefix):]
    return default


def number_option(name, env_name, default):
    """Positive number from `--name=N`, else from the environment variable, else `default`."""
    raw = option(name)
    source = f"--{name}"
    if raw in (None, ""):
        raw, source = os.getenv(env_name), env_name
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
        if value > 0:
            return value
    except ValueError:
        pass
    warn(f"{source}={raw!r} is not a positive number: using {default:g}.")
    return default


def configure_llm_limits():
    """Set the limits the API and the dashboard inherit (they read ECHO_LLM_* from the environment).

    A value given on the command line always wins, then .env / the shell, then the defaults here.
    Returns the explanation timeout in seconds.
    """
    timeout = number_option("ollama-timeout", "ECHO_LLM_TIMEOUT", DEFAULT_LLM_TIMEOUT)
    tokens = int(number_option("ollama-tokens", "ECHO_LLM_MAX_TOKENS", DEFAULT_LLM_MAX_TOKENS))
    os.environ["ECHO_LLM_TIMEOUT"] = f"{timeout:g}"
    os.environ["ECHO_LLM_MAX_TOKENS"] = str(tokens)
    os.environ.setdefault("OLLAMA_KEEP_ALIVE", KEEP_ALIVE)  # inherited by the 'ollama serve' we start
    return timeout


# ------------------------------------------------------------------ small network helpers
def port_open(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def http_ok(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:  # noqa: BLE001
        return False


def wait_until(check, timeout, interval=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(interval)
    return check()


def port_state(port, health_url):
    """'free' (nothing listens), 'healthy' (our service already answers) or 'busy' (another program holds it)."""
    if not port_open("127.0.0.1", port):
        return "free"
    return "healthy" if http_ok(health_url) else "busy"


def module_exists(name):
    """True when `python -m name` could find the module (never raises)."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def api_has_analyze():
    """Does the RUNNING API expose POST /analyze? (an API started before the analyzer was added does not)"""
    try:
        with urllib.request.urlopen(f"{API_URL}/openapi.json", timeout=3) as response:
            return "/analyze" in json.load(response).get("paths", {})
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ 1) database
def normalize_url(url):
    """localhost -> 127.0.0.1 (on Windows 'localhost' often resolves to ::1 while PostgreSQL listens on IPv4)."""
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() != "localhost":
        return url
    userinfo, at, hostport = parsed.netloc.rpartition("@")
    hostport = hostport.replace("localhost", "127.0.0.1", 1)
    return parsed._replace(netloc=f"{userinfo}{at}{hostport}").geturl()


def can_connect(url):
    try:
        import psycopg2

        psycopg2.connect(url, connect_timeout=3).close()
        return True
    except Exception:  # noqa: BLE001
        return False


def server_connection(parsed, dbname="postgres"):
    import psycopg2

    return psycopg2.connect(
        host=parsed.hostname, port=parsed.port or 5432, user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""), dbname=dbname, connect_timeout=3,
    )


def windows_postgres_service():
    """Name of the first installed 'postgresql*' Windows service, or None."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Service -Name 'postgresql*' -ErrorAction SilentlyContinue | Select-Object -First 1).Name"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    name = (result.stdout or "").strip()
    return name or None


def docker_ready():
    return run(["docker", "info"], capture_output=True, timeout=25)


def start_local_postgres(url):
    """Try to start a LOCAL PostgreSQL (Windows service first, then Docker). Returns True when the port opens."""
    parsed = urlparse(url)
    host, port = (parsed.hostname or "127.0.0.1"), parsed.port or 5432
    if host.lower() not in LOCAL_HOSTS:
        return port_open(host, port)
    if port_open(host, port):
        return True
    if "--no-pg-start" in ARGS:
        return False

    say(f"PostgreSQL is not listening on {host}:{port}: trying to start it ...")
    if os.name == "nt":
        service = windows_postgres_service()
        if service:
            say(f"starting Windows service '{service}'")
            if not run(["powershell", "-NoProfile", "-Command", f"Start-Service -Name '{service}'"],
                       capture_output=True):
                warn(f"could not start service '{service}' (open the terminal as Administrator, or start it in services.msc)")
            if wait_until(lambda: port_open(host, port), 30):
                return True

    if shutil.which("docker"):
        if not docker_ready():
            say("Docker is installed but its engine is not running: trying to start Docker Desktop (can take 1-2 minutes) ...")
            if os.name == "nt":
                exe = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe"
                if exe.exists():
                    subprocess.Popen([str(exe)])
            if not wait_until(docker_ready, 180, 3):
                warn("the Docker engine is not running: open Docker Desktop, wait for 'Engine running', then run again.")
        if docker_ready():
            say(f"starting Docker container '{DOCKER_PG_CONTAINER}' (the first run downloads the image)")
            if not run(["docker", "start", DOCKER_PG_CONTAINER], capture_output=True):
                user, password = unquote(parsed.username or "postgres"), unquote(parsed.password or "postgres")
                try:
                    result = subprocess.run(
                        ["docker", "run", "-d", "--name", DOCKER_PG_CONTAINER, "-p", f"{port}:5432",
                         "-e", f"POSTGRES_USER={user}", "-e", f"POSTGRES_PASSWORD={password}", "postgres:16"],
                        capture_output=True, text=True)
                    if result.returncode != 0:
                        lines = (result.stderr or result.stdout or "").strip().splitlines()
                        warn("docker run failed: " + (lines[-1] if lines else "unknown error"))
                except (OSError, subprocess.SubprocessError) as exc:
                    warn(f"docker run failed: {exc}")
            if wait_until(lambda: port_open(host, port), 120):
                return True
    else:
        say("Docker is not installed.")
    say("To install PostgreSQL without Docker (run PowerShell as Administrator):")
    say('  winget install -e --id PostgreSQL.PostgreSQL.16 --override "--mode unattended --superpassword postgres --serverport 5432"')
    return port_open(host, port)


def ensure_database():
    """Return DATABASE_URL when PostgreSQL answers (creating the database if it is missing), else None."""
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        warn("psycopg2 is not installed: pip install psycopg2-binary")
        return None

    url = os.getenv("DATABASE_URL")
    if not url:
        warn("DATABASE_URL is not set. Add it to .env, e.g. postgresql://postgres:PASSWORD@127.0.0.1:5432/echo")
        return None
    url = normalize_url(url)
    if can_connect(url):
        say("PostgreSQL: connected")
        return url

    parsed = urlparse(url)
    name = parsed.path.lstrip("/")
    start_local_postgres(url)

    last_error = {"message": ""}

    def server_accepts_logins():
        try:
            server_connection(parsed).close()
            return True
        except Exception as exc:  # noqa: BLE001
            last_error["message"] = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
            return False

    if not wait_until(server_accepts_logins, 30):
        warn(f"PostgreSQL is not reachable: {last_error['message']}")
        say("Check that PostgreSQL is running and that the host, port, user and password in DATABASE_URL are right.")
        return None

    try:  # the server is up while the database may not exist yet
        conn = server_connection(parsed)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if not cur.fetchone():
                cur.execute('CREATE DATABASE "' + name.replace('"', '""') + '"')
                say(f"PostgreSQL: created database '{name}'")
        conn.close()
    except Exception as exc:  # noqa: BLE001
        warn(f"could not create database '{name}': {str(exc).strip().splitlines()[0]}")
        return None
    if can_connect(url):
        say("PostgreSQL: connected")
        return url
    warn(f"PostgreSQL is up but connecting to '{name}' failed")
    return None


def apply_migrations(url):
    import psycopg2

    files = sorted(Path("db/migrations").glob("*.sql"))
    if not files:
        warn("No db/migrations/*.sql found: tables were not created.")
        return
    conn = psycopg2.connect(url)
    try:
        for path in files:
            try:
                with conn, conn.cursor() as cur:
                    cur.execute(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                warn(f"migration {path.name} failed: {str(exc).splitlines()[0]}")
        say(f"migrations applied: {', '.join(p.name[:3] for p in files)}")
    finally:
        conn.close()


def benchmark_runs(url):
    import psycopg2

    try:
        with psycopg2.connect(url) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM bronze.benchmark_runs")
            return cur.fetchone()[0]
    except Exception:  # noqa: BLE001
        return None


def run_dbt(url):
    project = next((p for p in ROOT.glob("**/dbt_project.yml") if not {"dbt_packages", ".venv"} & set(p.parts)), None)
    if not project or not shutil.which("dbt"):
        say("dbt skipped (no dbt_project.yml found, or dbt is not installed: pip install dbt-postgres)")
        return
    parsed, query = urlparse(url), parse_qs(urlparse(url).query)
    env = dict(os.environ,
               ECHO_DB_HOST=(query.get("host") or [parsed.hostname or "127.0.0.1"])[0],
               ECHO_DB_USER=parsed.username or "postgres", ECHO_DB_PASSWORD=parsed.password or "",
               ECHO_DB_NAME=parsed.path.lstrip("/") or "postgres")
    for step in (["deps"], ["run"], ["test"]):
        run(["dbt", *step, "--profiles-dir", str(project.parent)], cwd=project.parent, env=env)


# ------------------------------------------------------------------ 2) Ollama
def ollama_up():
    return http_ok(f"{OLLAMA_URL}/api/tags", timeout=2)


def ollama_has_model(model):
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as response:
            names = [m.get("name", "") for m in json.load(response).get("models", [])]
    except Exception:  # noqa: BLE001
        return False
    base = model.split(":")[0]
    return any(n == model or (":" not in model and n.split(":")[0] == base) for n in names)


def warm_up_model(model, wait_for_model=0.0, load_timeout=WARMUP_LOAD_TIMEOUT):
    """Load `model` into Ollama's memory so the FIRST explanation is as fast as the others.

    Waits up to `wait_for_model` seconds for the model to be installed (a pull may still be running), then sends an
    empty request with keep_alive (the documented way to preload). Bounded by `load_timeout`; never raises.
    Returns True when the model answered.
    """
    if wait_for_model and not wait_until(lambda: ollama_has_model(model), wait_for_model, 3):
        return False
    body = json.dumps({"model": model, "prompt": "", "stream": False, "keep_alive": KEEP_ALIVE}).encode("utf-8")
    request = urllib.request.Request(f"{OLLAMA_URL}/api/generate", data=body, method="POST",
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=load_timeout) as response:
            ok = 200 <= response.status < 300
    except Exception as exc:  # noqa: BLE001
        say(f"Ollama warm-up skipped ({type(exc).__name__}); the first explanation may be slower.")
        return False
    if ok:
        say(f"Ollama: model '{model}' is loaded in memory (kept for {KEEP_ALIVE})")
    return ok


def setup_ollama(llm_timeout):
    if "--no-ollama" in ARGS:
        return
    if not shutil.which("ollama") and not ollama_up():
        say("Ollama is not installed (https://ollama.com): explanations use the deterministic text.")
        return
    start_timeout = number_option("ollama-start-timeout", "ECHO_OLLAMA_START_TIMEOUT", DEFAULT_START_TIMEOUT)
    pull_timeout = number_option("pull-timeout", "ECHO_OLLAMA_PULL_TIMEOUT", DEFAULT_PULL_TIMEOUT)
    if ollama_up():
        say("Ollama: already running")
    else:
        start("ollama", ["ollama", "serve"])
        if not wait_until(ollama_up, start_timeout):
            warn(f"Ollama did not answer within {start_timeout:g} s: explanations will use the deterministic text.")
            return
    model = os.getenv("ECHO_LLM_MODEL", "llama3.2")
    pulling = False
    if ollama_has_model(model):
        say(f"Ollama: model '{model}' is installed")
    else:
        pulling = True
        start("ollama pull", ["ollama", "pull", model], limit=pull_timeout)
    say(f"Ollama limits: one explanation waits at most {llm_timeout:g} s and writes at most "
        f"{os.environ.get('ECHO_LLM_MAX_TOKENS')} tokens; after that the deterministic text is shown.")
    if "--no-warmup" not in ARGS:
        threading.Thread(target=warm_up_model, args=(model, pull_timeout if pulling else 0.0),
                         daemon=True, name="ollama-warmup").start()


# ------------------------------------------------------------------ 3) services
def start_service(name, port, health_url, cmd):
    """Start `cmd` unless the service already runs. Returns 'started' | 'reused' | 'busy'."""
    state = port_state(port, health_url)
    if state == "free":
        start(name, cmd)
        return "started"
    if state == "healthy":
        say(f"{name} is already running on port {port}: reusing it (stop it and run again if you changed its code).")
        return "reused"
    warn(f"port {port} is used by another program, so the {name} was NOT started. Close that program or free the port.")
    return "busy"


# ------------------------------------------------------------------ 4) main
def main():
    llm_timeout = configure_llm_limits()  # before the API / dashboard start: they inherit these variables

    if "--test" in ARGS:
        if Path("tests/test_analyzer.py").exists():
            say("running the SQL analyzer tests ...")
            if not run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_analyzer.py"]):
                warn("SQL analyzer tests FAILED (see the output above).")
        else:
            warn("--test: tests/test_analyzer.py was not found.")

    url = None if "--no-db" in ARGS else ensure_database()
    if url:
        os.environ["DATABASE_URL"] = url  # the API, dashboard and benchmark scripts inherit it
        apply_migrations(url)
    elif "--no-db" not in ARGS:
        warn("running WITHOUT PostgreSQL: runs are not saved, 'Save to benchmark' and dbt are unavailable.")

    if not Path("echo_benchmark.duckdb").exists():
        say("building echo_benchmark.duckdb ...")
        if not run([sys.executable, "-m", "benchmark.data_generator"]):
            warn("benchmark.data_generator failed: echo_benchmark.duckdb was not built.")
    if not Path("benchmark/generated_cases.json").exists():
        say("building generated_cases.json ...")
        if not run([sys.executable, "-m", "benchmark.query_generator"]):
            warn("benchmark.query_generator failed: generated_cases.json was not built.")

    if url and ("--benchmark" in ARGS or benchmark_runs(url) == 0):
        say("running the benchmark and loading it into PostgreSQL ...")
        mode = [] if "--full" in ARGS else ["--quick"]
        if not run([sys.executable, "-m", "benchmark.run_benchmark", *mode, "--load-db"]):
            warn("the benchmark run failed.")
    if url and "--dbt" in ARGS:
        run_dbt(url)
    if url:
        if module_exists("benchmark.init_saved_cases_db"):
            run([sys.executable, "-m", "benchmark.init_saved_cases_db", "--check"])  # "Save to benchmark" readiness
        else:
            say("benchmark/init_saved_cases_db.py not found: skipping the 'Save to benchmark' readiness check.")

    setup_ollama(llm_timeout)

    api_state = start_service("API", 8000, f"{API_URL}/health",
                              [sys.executable, "-m", "uvicorn", "api.main:app", "--port", "8000"])
    dash_state = start_service("dashboard", 8501, f"{DASHBOARD_URL}/_stcore/health",
                               [sys.executable, "-m", "streamlit", "run", "dashboard/app.py"])

    api_ready = api_state != "busy" and wait_until(lambda: http_ok(f"{API_URL}/health"), 60)
    dashboard_ready = dash_state != "busy" and wait_until(lambda: http_ok(f"{DASHBOARD_URL}/_stcore/health"), 60)
    if api_state != "busy" and not api_ready:
        warn(f"the API did not answer on {API_URL}/health within 60 s.")
    if dash_state != "busy" and not dashboard_ready:
        warn(f"the dashboard did not answer on {DASHBOARD_URL} within 60 s.")

    if api_ready and module_exists("Engine.analyzer"):
        has = api_has_analyze()
        if has is False:
            warn("the running API has no POST /analyze: it was started before the SQL analyzer was added. "
                 "Stop it (Ctrl+C in its window or kill the process on port 8000) and run again.")
        elif has:
            say("SQL analyzer: POST /analyze is available")

    if api_ready and dashboard_ready and not problems:
        say("READY  Dashboard: http://localhost:8501   API: http://localhost:8000/docs   (Ctrl+C to stop)")
    elif api_ready and dashboard_ready:
        say("READY WITH WARNINGS  Dashboard: http://localhost:8501   API: http://localhost:8000/docs   (Ctrl+C to stop)")
    else:
        say("STARTED WITH PROBLEMS (see warnings above)   (Ctrl+C to stop)")
    if problems:
        say("Summary of warnings:")
        for item in problems:
            say(f"  - {item}")

    try:
        while True:
            time.sleep(2)
            enforce_limits()  # stops 'ollama pull' if it exceeds --pull-timeout
            for name, proc in procs:
                if name in ("API", "dashboard") and proc.poll() not in (None, 0):
                    say(f"{name} stopped with code {proc.returncode}")
                    return
    except KeyboardInterrupt:
        pass
    finally:
        for _, proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for cleanup in cleanups:
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass
        say("stopped.")


if __name__ == "__main__":
    main()