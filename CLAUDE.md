# Claude Instructions for Rein

## Repository Structure

```
/srv/src/rein/          -- DEV: working copy, daemon runs from here
/srv/src/rein/        -- RELEASE: clean copy for GitHub push
```

## Release Flow (applies to ALL opensource projects)

```
/srv/src/{project}      -- develop, test, commit here
        |
        v
/srv/src/{project}   -- sync, review, push to GitHub
        |
        v
GitHub: dklymentiev/{repo}    -- public, clients pull from here
```

### Opensource projects on this server

| Project | Dev path | Opensource path | GitHub repo |
|---------|----------|-----------------|-------------|
| Rein | `/srv/src/rein` | `/srv/src/rein` | `dklymentiev/rein-orchestrator` |
| Mesh | `/srv/src/mesh` | `/srv/src/mesh` | `dklymentiev/mesh` |
| Agent Memory | `/srv/src/agent-memory` | `/srv/src/agent-memory` | `dklymentiev/agent-memory` |
| Screenbox | `/srv/src/screenbox` | `/srv/src/screenbox` | `dklymentiev/screenbox` |

### How to release

1. Commit and test in `/srv/src/{project}`
2. `cd /srv/src/{project}`
3. `git pull dev main` (syncs from scripts/)
4. Review changes: `git log dev/main..main` or `git diff`
5. `git push origin main` (pushes to GitHub)
6. Create tag/release on GitHub if needed

### Rules

- **NEVER push directly from /srv/src/ to GitHub** -- always go through /srv/src/
- **NEVER push without running tests first**
- The `/srv/src/` remote `github` should NOT be used for push (legacy, remove if present)
- `/srv/src/` remote `dev` points to local `/srv/src/` path
- `/srv/src/` remote `origin` points to GitHub

## Rein-Specific

### Running daemon

```bash
# Daemon runs from /srv/src/rein (not opensource)
python3 -m rein --daemon --agents-dir /server/agents --max-workflows 25 --daemon-interval 2
```

### Testing

```bash
cd /srv/src/rein
python3 -m pytest tests/ -q --ignore=tests/test_characterization.py --ignore=tests/test_containment_sweep.py --ignore=tests/test_cli.py
```

Characterization tests require real API keys and are slow. Run separately:
```bash
REGENERATE_GOLDEN=1 python3 -m pytest tests/test_characterization.py
```

### Key architecture

- `run_count` (in_count): how many times routing directed to a block. Used for loop protection (max_runs).
- `completed_runs` (out_count): how many times block actually finished. Used for step mode resume.
- These are separate counters. Do not conflate them.
