"""Run the discovery, verification and formal revision sessions in serial turns."""


async def run_independent_work(runtime, lead_session, task):
    # Each turn allows a single logical model request, including nested checks.
    # Give every available role a turn before asking any of them again.
    runtime._recover_queued_findings()
    discovery_result = None
    while True:
        active = False
        if discovery_result is None:
            discovery_result = await runtime._advance(runtime._session, lead_session, "lead", task)
            active = True
        for verification in runtime._latest_verifications().values():
            if verification["status"] == "open":
                await runtime._advance_verification(verification)
                active = True
        for feedback in runtime._revision_feedback():
            if runtime._completion(feedback["session_id"]) is None:
                await runtime._advance(runtime._revise, feedback)
                active = True
        if not active:
            await runtime._recover_research()
            return discovery_result
