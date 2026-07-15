"""Diagnostic: attempt a SIP dial and print the full error."""
import asyncio
import os
import ssl

import aiohttp
import certifi
from dotenv import load_dotenv

load_dotenv(".env")


async def main():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ctx))

    from livekit import api as lk_api

    lk = lk_api.LiveKitAPI(
        url=os.getenv("LIVEKIT_URL"),
        api_key=os.getenv("LIVEKIT_API_KEY"),
        api_secret=os.getenv("LIVEKIT_API_SECRET"),
        session=session,
    )

    trunk_id = os.getenv("OUTBOUND_TRUNK_ID", "")
    phone = os.getenv("VOBIZ_OUTBOUND_NUMBER", "")
    print(f"\n Trunk ID : {trunk_id}")
    print(f" Caller ID: {phone}")
    print(f" Dialing  : +916265581678\n")

    try:
        # Create a temporary room first (required before SIP participant)
        room_name = "diag-sip-test"
        await lk.room.create_room(
            lk_api.CreateRoomRequest(name=room_name, empty_timeout=30, max_participants=2)
        )
        print(f" Room '{room_name}' created OK")

        result = await lk.sip.create_sip_participant(
            lk_api.CreateSIPParticipantRequest(
                room_name=room_name,
                sip_trunk_id=trunk_id,
                sip_call_to="+916265581678",
                participant_identity="sip_diag",
                wait_until_answered=False,   # don't block — just see if dispatch succeeds
            )
        )
        print(f"\n SUCCESS — SIP dispatch accepted by LiveKit")
        print(f" SIP Call ID : {result.sip_call_id}")
        print(f" Participant : {result.participant_identity}")
        print("\n This means LiveKit accepted the call. If the phone still didn't ring,")
        print(" the issue is between LiveKit and Vobiz (SIP auth / registration).")

    except Exception as exc:
        print(f"\n FULL ERROR: {type(exc).__name__}: {exc}")
        code = getattr(exc, "code", None)
        msg  = getattr(exc, "message", str(exc))
        print(f"\n Error code   : {code}")
        print(f" Error message: {msg}")
        print()
        if "not_found" in str(exc).lower() or "404" in str(exc):
            print(" → Trunk ST_ ID not found in this LiveKit project.")
            print("   Check: LiveKit dashboard → Telephony → SIP Trunks")
            print("   Your trunk ID in .env:", trunk_id)
        elif "unauthorized" in str(exc).lower() or "401" in str(exc) or "407" in str(exc):
            print(" → SIP auth rejected by Vobiz (wrong username/password in trunk).")
            print("   Fix: run 'python setup_trunk.py' or click Sync in dashboard.")
        elif "forbidden" in str(exc).lower() or "403" in str(exc):
            print(" → Vobiz rejected the call — account may be suspended or number not provisioned.")
        elif "486" in str(exc):
            print(" → Destination busy.")
        elif "503" in str(exc):
            print(" → Vobiz gateway unreachable.")
        else:
            print(" → Unknown SIP error — check Vobiz account status.")

    await lk.aclose()
    await session.close()


if __name__ == "__main__":
    asyncio.run(main())
