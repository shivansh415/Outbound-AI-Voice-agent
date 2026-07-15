import { NextResponse } from 'next/server';
import { agentDispatchClient, AGENT_NAME } from '@/lib/server-utils';

export async function POST(request: Request) {
    try {
        const body = await request.json();
        const { numbers, prompt } = body;

        if (!numbers || !Array.isArray(numbers) || numbers.length === 0) {
            return NextResponse.json({ error: "List of phone numbers is required" }, { status: 400 });
        }

        const results = [];

        // Simple sequential queue. For large campaigns, move this to a real
        // job queue (BullMQ/Redis) or use the FastAPI campaign scheduler.
        for (const phoneNumber of numbers) {
            try {
                const roomName = `call-${phoneNumber.replace(/\+/g, '')}-${Math.floor(Math.random() * 10000)}`;

                // Worker dials the SIP number itself; we only dispatch the agent
                // with metadata. Blank system_prompt -> Hindi Skyline persona.
                const metadata = JSON.stringify({
                    phone_number: phoneNumber,
                    lead_name: "there",
                    ...(prompt ? { system_prompt: prompt } : {}),
                });

                const dispatch = await agentDispatchClient.createDispatch(roomName, AGENT_NAME, {
                    metadata,
                });

                results.push({ phoneNumber, status: 'dispatched', id: dispatch.id });

                // Small delay to avoid flooding the API.
                await new Promise(r => setTimeout(r, 200));

            } catch (e: any) {
                console.error(`Failed to dispatch ${phoneNumber}:`, e);
                results.push({ phoneNumber, status: 'failed', error: e.message });
            }
        }

        return NextResponse.json({
            success: true,
            message: `Processed ${numbers.length} numbers`,
            results,
        });

    } catch (error: any) {
        console.error("Queue error:", error);
        return NextResponse.json({ error: error.message }, { status: 500 });
    }
}
