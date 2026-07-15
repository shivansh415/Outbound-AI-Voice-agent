"""Test Gemini API key and list all available Live models."""
import asyncio
import os
import httpx
from dotenv import load_dotenv

load_dotenv(".env")

API_KEY = os.getenv("GOOGLE_API_KEY", "")
print(f"API key ends with: ...{API_KEY[-6:]}")
print()


async def main():
    async with httpx.AsyncClient(timeout=15) as c:

        # Try both API versions
        for version in ("v1beta", "v1alpha"):
            url = f"https://generativelanguage.googleapis.com/{version}/models?key={API_KEY}&pageSize=100"
            r = await c.get(url)
            if r.status_code != 200:
                print(f"[{version}] List models HTTP {r.status_code}: {r.text[:200]}")
                continue

            models = r.json().get("models", [])
            print(f"[{version}] Total models available: {len(models)}")

            # Find Live / bidi / realtime models
            live_models = []
            for m in models:
                name = m.get("name", "")
                methods = m.get("supportedGenerationMethods", [])
                if (
                    "live" in name.lower()
                    or "bidi" in str(methods).lower()
                    or "bidiGenerateContent" in methods
                ):
                    live_models.append((name, methods))

            if live_models:
                print(f"  Live/bidi-capable models:")
                for name, methods in live_models:
                    short = name.replace("models/", "")
                    print(f"    ✅ {short}  — methods: {methods}")
            else:
                print(f"  ❌ No Live models found in {version}")

            # Also show all flash/gemini models for reference
            flash = [m["name"].replace("models/","") for m in models
                     if "flash" in m.get("name","").lower() or "gemini" in m.get("name","").lower()]
            if flash:
                print(f"  All Gemini/Flash models ({len(flash)}):")
                for n in sorted(set(flash)):
                    print(f"    • {n}")
            print()

asyncio.run(main())
