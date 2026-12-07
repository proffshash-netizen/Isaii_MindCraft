import { NextRequest, NextResponse } from "next/server";

const backendUrl = (process.env.BACKEND_URL || "http://localhost:8000").replace(/\/$/, "");

export async function POST(req: NextRequest) {
  try {
    const formData = await req.formData();
    const headers: Record<string, string> = {};
    const accessCode = process.env.UPLOAD_ACCESS_CODE?.trim();
    if (accessCode) {
      headers["X-Upload-Access-Code"] = accessCode;
    }

    const upstream = await fetch(`${backendUrl}/api/upload`, {
      method: "POST",
      headers,
      body: formData,
    });

    const data = await upstream.json().catch(() => ({
      detail: `Upstream error (${upstream.status})`,
    }));
    return NextResponse.json(data, { status: upstream.status });
  } catch {
    return NextResponse.json(
      { detail: "Failed to reach backend upload service." },
      { status: 502 }
    );
  }
}
