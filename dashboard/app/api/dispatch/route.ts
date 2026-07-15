import { NextResponse } from 'next/server';
import { agentDispatchClient, AGENT_NAME } from '@/lib/server-utils';

export async function POST(request: Request) {
    try {
        const body = await request.json();
        const { phoneNumber, prompt, leadName } = body;

        if (!phoneNumber) {
            return NextResponse.json({ error: "Phone number is required" }, { status: 400 });
        }

        // Unique room per call.
        const roomName = `call-${phoneNumber.replace(/\+/g, '')}-${Math.floor(Math.random() * 10000)}`;

        // Metadata is read by the Python worker (agent.py -> ctx.job.metadata).
        // The worker dials the SIP number itself using OUTBOUND_TRUNK_ID from
        // Supabase settings / env, so we do NOT create a SIP participant here.
        // A blank/omitted system_prompt makes the agent fall back to the Hindi
        // Skyline Developers persona in prompts.py (DEFAULT_SYSTEM_PROMPT).
        const metadata = JSON.stringify({
            phone_number: phoneNumber,
            lead_name: leadName || "there",
            ...(prompt ? { system_prompt: prompt } : {}),
        });

        console.log(`Dispatching agent '${AGENT_NAME}' to ${phoneNumber} in room ${roomName}`);

        const dispatch = await agentDispatchClient.createDispatch(roomName, AGENT_NAME, {
            metadata,
        });

        return NextResponse.json({
            success: true,
            roomName,
            dispatchId: dispatch.id,
        });

    } catch (error: any) {
        console.error("Error dispatching call:", error);
        return NextResponse.json({ error: error.message || "Internal Server Error" }, { status: 500 });
    }
}
