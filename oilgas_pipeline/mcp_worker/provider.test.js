import {test} from "node:test";
import {Miniflare,convertV4MiniflareOptions} from "miniflare";
import {randomBytes} from "node:crypto";
import {probe} from "./probe.js";

test("local workerd OAuth with KV, PKCE, contracts and revocation",async()=>{
  const ISSUER="https://worker.invalid";
  const OPERATOR_KEY=randomBytes(32).toString("base64url");
  const mf=new Miniflare(convertV4MiniflareOptions({workers:[{name:"training",modules:true,scriptPath:".wrangler/bundle/worker.js",
    compatibilityDate:"2026-01-15",kvNamespaces:["OAUTH_KV"],bindings:{ISSUER,OPERATOR_KEY}}]}));
  try {
    await probe(ISSUER,OPERATOR_KEY,(u,o)=>mf.dispatchFetch(u,o),process.env.CHECK_EXPIRY==="yes");
  } finally {await mf.dispose();}
});
