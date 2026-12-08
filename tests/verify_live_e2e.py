"""End-to-end live verification against a running CC2 Converter and Manyfold instance.

Environment variables:
    CC2_URL: Base URL of the running CC2 Converter (default: http://localhost:8090)
    MANYFOLD_URL: Base URL of the Manyfold instance (default: http://localhost:3214)
    CC2_ADMIN_TOKEN: Optional admin token; when set, sent via `X-Admin-Token` on all converter API calls
    MANYFOLD_OAUTH_SCOPES: Must include `delete` for the final temporary-model cleanup step
"""

import json
import os
from pathlib import Path
import time
import httpx

BASE_URL = os.environ.get("CC2_URL", "http://localhost:8090").rstrip("/")
MANYFOLD_URL = os.environ.get("MANYFOLD_URL", "http://localhost:3214").rstrip("/")
ADMIN_TOKEN = os.environ.get("CC2_ADMIN_TOKEN", "").strip()
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "bambu_motormounts.3mf"


def main():
    headers = {"X-Admin-Token": ADMIN_TOKEN} if ADMIN_TOKEN else {}
    with httpx.Client(timeout=60.0, headers=headers) as client:
        # 1. Health & status
        r_health = client.get(f"{BASE_URL}/healthz")
        r_health.raise_for_status()
        print("1. /healthz:", r_health.json())

        r_stat = client.get(f"{BASE_URL}/api/status")
        r_stat.raise_for_status()
        print("2. /api/status:", r_stat.json())

        # 2. Server folder browser
        r_fs = client.get(f"{BASE_URL}/api/fs/list")
        r_fs.raise_for_status()
        print("3. /api/fs/list roots:", [e["path"] for e in r_fs.json()["entries"]])

        # 3. Upload & convert a real Bambu Studio 3MF file via /api/convert/upload
        with open(FIXTURE, "rb") as f:
            r_up = client.post(
                f"{BASE_URL}/api/convert/upload",
                files=[("files", ("bambu_motormounts.3mf", f, "application/octet-stream"))],
                data={"relative_paths": json.dumps(["bambu_motormounts.3mf"]), "force": "true"},
            )
        r_up.raise_for_status()
        job_info = r_up.json()
        job_id = job_info["job_id"]
        print("4. Started upload conversion job:", job_info)

        # Poll until completed
        for _ in range(20):
            r_job = client.get(f"{BASE_URL}/api/jobs/{job_id}")
            r_job.raise_for_status()
            j = r_job.json()
            if j["status"] == "completed":
                rep = j["reports"][0]
                print(
                    f"5. Job completed! Status={rep['status']}, Target={rep['target']['process']}, "
                    f"Filaments={[f['target_preset'] for f in rep['target']['filaments']]}, "
                    f"Carried={rep['carried']}"
                )
                out_file = rep["output_file"]
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Job did not complete in time")

        # 4. Prepare Manyfold metadata review package
        r_prep = client.post(
            f"{BASE_URL}/api/manyfold/prepare",
            json={"paths": [out_file], "use_ai": True},
        )
        r_prep.raise_for_status()
        prep_data = r_prep.json()
        pkg = prep_data["packages"][0]
        print(
            "6. Prepared Manyfold package:",
            "Title=", pkg["title"],
            "Tags=", pkg["tags"],
            "Files=", [f["name"] for f in pkg["files"]],
        )

        # 5. Upload test model to Manyfold via /api/manyfold/upload, verify, then clean up test model
        r_mf = client.post(
            f"{BASE_URL}/api/manyfold/upload",
            json={
                "title": "CC2 Converter E2E Verification Test",
                "existing_model_id": "",
                "creator": "",
                "collection": "",
                "tags": ["cc2conv-test", "elegoo-cc2"],
                "license": "CC-BY-4.0",
                "source_url": "https://makerworld.com/en",
                "description": "Automated end-to-end verification test model from CC2 3MF Converter.",
                "sensitive": False,
                "file_paths": [f["path"] for f in pkg["files"]],
            },
        )
        r_mf.raise_for_status()
        mf_res = r_mf.json()
        model_id = mf_res["model_id"]
        print("7. Uploaded test model to Manyfold:", mf_res)

        # Delete the temporary test model from Manyfold so user's library stays spotless
        from cc2conv.manyfold.client import ManyfoldClient, ACCEPT_V0
        import asyncio

        async def _cleanup():
            mfc = ManyfoldClient()
            tok = await mfc.get_token()
            async with httpx.AsyncClient(timeout=30.0) as ac:
                try:
                    g = await ac.get(
                        f"{MANYFOLD_URL}/models/{model_id}",
                        headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                    )
                    g.raise_for_status()
                    print("8. Verified model via Manyfold GET /models/{id}:", g.status_code, g.json().get("name"))
                finally:
                    d = await ac.delete(
                        f"{MANYFOLD_URL}/models/{model_id}",
                        headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                    )
                    d.raise_for_status()
                    print("9. Cleaned up temporary Manyfold test model:", d.status_code)

        asyncio.run(_cleanup())


if __name__ == "__main__":
    main()
