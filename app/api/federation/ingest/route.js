import { NextResponse } from "next/server";
import { createClient } from "@supabase/supabase-js";

// Where the browser extension delivers federation matches — US Squash today,
// whatever comes next tomorrow. Authenticated with a personal ingest token, not
// a session, so it works from an extension.
export const dynamic = "force-dynamic";

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type, x-ingest-token",
  "Access-Control-Max-Age": "86400",
};

// Only sources the server knows about. The extension names its source in the
// body, and a body is not a thing to trust with a table key.
const SOURCES = new Set(["ussquash"]);

const MAX_ITEMS = 500;

export async function OPTIONS(){
  return new NextResponse(null, { status: 204, headers: CORS });
}

export async function POST(request){
  const token = (request.headers.get("x-ingest-token") || "").trim();
  if(token.length < 32){
    return NextResponse.json({ error: "Missing ingest token. Copy it from the planner's Settings tab." }, { status: 401, headers: CORS });
  }

  let body;
  try { body = await request.json(); }
  catch { return NextResponse.json({ error: "Body must be JSON." }, { status: 400, headers: CORS }); }

  const source = String((body && body.source) || "").trim();
  if(!SOURCES.has(source)){
    return NextResponse.json({ error: `Unknown federation source: ${source || "(none)"}.` }, { status: 400, headers: CORS });
  }

  const players = Array.isArray(body && body.players) ? body.players : [];
  const matches = Array.isArray(body && body.matches) ? body.matches : [];
  if(!players.length && !matches.length){
    return NextResponse.json({ error: 'Expected {"players": [...]} or {"matches": [...]}.' }, { status: 400, headers: CORS });
  }
  if(players.length > MAX_ITEMS || matches.length > MAX_ITEMS){
    return NextResponse.json({ error: `Send at most ${MAX_ITEMS} of each per request.` }, { status: 413, headers: CORS });
  }

  const supabase = createClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL,
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY,
    { auth: { persistSession: false, autoRefreshToken: false } }
  );

  const { data, error } = await supabase.rpc("ingest_federation", {
    p_token: token, p_source: source, p_players: players, p_matches: matches,
  });

  if(error){
    const badToken = /invalid ingest token/i.test(error.message || "");
    return NextResponse.json(
      { error: badToken ? "That ingest token is not recognised." : error.message },
      { status: badToken ? 401 : 500, headers: CORS }
    );
  }

  return NextResponse.json(data || { players: 0, matches: 0, scored: 0 }, { headers: CORS });
}
