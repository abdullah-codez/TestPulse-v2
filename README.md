# TestPulse v2

Autonomous QA for Python / FastAPI / SQLite backends. See `CLAUDE.md` and `docs/`.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env   # then fill in the two keys
docker build -f docker/Dockerfile.sandbox -t testpulse/sandbox:latest docker/
python -m testpulse prepare fixtures/shoplite
```
