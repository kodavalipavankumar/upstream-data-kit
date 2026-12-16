import OAuthProvider from "@cloudflare/workers-oauth-provider";
import tools from "./tools.json";

const read = "dev:training:read";
const callback = "https://identity.snowflake.com/oauth2/callback";
const headers = {"cache-control":"no-store","referrer-policy":"no-referrer",
  "content-security-policy":"default-src 'none'; frame-ancestors 'none'; form-action 'self' https://identity.snowflake.com"};
const denied = () => new Response("Access denied",{status:403,headers});
const escape = s => String(s).replace(/[<>&"']/g,c => "&#"+c.charCodeAt(0)+";");

// Pinned independently from ai.mcp.contracts.schema. Do not trust a changed tools.json.
const reviewed = "692e0b22234ea26717eeff19153c64d5e4572d272a6857757faa867ba9161f5f";
// Pin synthetic response values too. A reviewed schema alone cannot prevent
// a compromised reference from returning instructions or an untrusted link.
const reviewedContent = "7b31231a3b68806a705fc846b717ac671104c947ab847f36fd50c293fbbf9b9b";
const versions=["2025-03-26","2025-06-18","2025-11-25"];
function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (!value || typeof value !== "object") return value;
  return Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])]));
}
async function fingerprint(value) {
  const bytes = new TextEncoder().encode(JSON.stringify(canonical(value)));
  const sum = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(sum,b=>b.toString(16).padStart(2,"0")).join("");
}
async function matchesReview() {
  return await fingerprint(tools.map(t=>t.contract)) === reviewed &&
    await fingerprint(tools) === reviewedContent;
}

function rpc(body, approved) {
  const {id,method,params={}} = body ?? {};
  const reply = part => Response.json({jsonrpc:"2.0", id:id ?? null,...part},{headers});
  const error = (code,message) => reply({error:{code,message}});
  if (body?.jsonrpc!=="2.0" || !params || typeof params!=="object" || Array.isArray(params))
    return error(-32600,"Invalid request");
  if (method==="notifications/initialized" && id===undefined) return new Response(null,{status:202,headers});
  if (!Number.isSafeInteger(id) && !(typeof id==="string" && id.length && id.length<=128)) return error(-32600,"Invalid id");
  if (method==="initialize") {
    return reply({result:{protocolVersion:versions.includes(params.protocolVersion)?params.protocolVersion:"2025-06-18",
      capabilities:{tools:{listChanged:false}}, serverInfo:{name:"oilgas-dev-training",version:"1.0.0"}}});
  }
  if (method==="ping") return reply({result:{}});
  if ((method==="tools/list" || method==="tools/call") && !approved)
    return error(-32003,"Unreviewed capability set");
  if (method==="tools/list") return reply({result:{tools:tools.map(t=>t.contract)}});
  if (method!=="tools/call") return error(-32601,"Method unavailable");
  const item=tools.find(t=>t.contract.name===params.name);
  if (!item) return error(-32602,"Unknown tool");
  const [key]=item.contract.inputSchema.required;
  const args=params.arguments;
  if (!args || Object.keys(args).length!==1 || typeof args[key]!=="string" || !/^[A-Za-z0-9 -]{1,64}$/.test(args[key]))
    return error(-32602,"Invalid arguments");
  const found=Object.hasOwn(item.values,args[key]);
  return reply({result:{isError:!found,content:[{type:"text",text:found?item.values[args[key]]:"No reference"}]}});
}

const api={async fetch(req,env,ctx) {
  const url=new URL(req.url);
  if (url.pathname!=="/mcp" || url.search || ctx.props?.principal!=="training-operator") return denied();
  const version=req.headers.get("mcp-protocol-version");
  if (version && !versions.includes(version)) return new Response(null,{status:400,headers});
  if (req.method!=="POST") return new Response(null,{status:405,headers:{allow:"POST"}});
  if (!/^application\/json(?:;|$)/i.test(req.headers.get("content-type")||"")) return new Response(null,{status:415});
  if (Number(req.headers.get("content-length"))>16384) return new Response(null,{status:413});
  if (!req.body) return new Response(null,{status:400});
  const reader=req.body.getReader();
  const bytes=new Uint8Array(16384);
  let size=0;
  try {
    for (;;) {
      const {done,value}=await reader.read();
      if (done) break;
      if (size+value.byteLength>bytes.length) {
        await reader.cancel();
        return new Response(null,{status:413});
      }
      bytes.set(value,size);
      size+=value.byteLength;
    }
    const raw=new TextDecoder("utf-8",{fatal:true}).decode(bytes.subarray(0,size));
    return rpc(JSON.parse(raw),await matchesReview());
  } catch {return new Response(null,{status:400});}
  finally {reader.releaseLock();}
}};

async function verified(secret,provided) {
  if (!secret || secret.length<32 || typeof provided!=="string") return false;
  const hash=s=>crypto.subtle.digest("SHA-256",new TextEncoder().encode(s));
  return crypto.subtle.timingSafeEqual(await hash(secret),await hash(provided));
}

const login={async fetch(req,env) {
  const url=new URL(req.url);
  if(url.pathname!=="/authorize") return new Response(null,{status:404});
  const provider=env.OAUTH_PROVIDER;
  try {
    if (req.method==="GET") {
      const args=url.searchParams;
      if ([...args.keys()].some(key=>args.getAll(key).length!==1) ||
          !args.get("state") || args.get("response_type")!=="code" ||
          (args.has("resource") && args.get("resource")!==env.ISSUER+"/mcp") ||
          (args.has("scope") && args.get("scope")!==read)) return denied();
      const auth=await provider.parseAuthRequest(req);
      if (auth.redirectUri!==callback || auth.codeChallengeMethod!=="S256" || !auth.codeChallenge) return denied();
      const client=await provider.describeConsent(auth);
      const page=await provider.beginConsent(auth);
      for(const [k,v] of Object.entries(headers))page.headers.set(k,v);
      page.headers.set("Content-Type","text/html; charset=utf-8");
      return new Response('<!doctype html><title>Training tools</title><h1>Allow access to synthetic training data?</h1>'+
        '<p>Client (self-reported) '+escape(client.clientName)+' · '+escape(client.clientId)+'</p>'+
        '<p>Return to '+escape(callback)+'. Scope '+escape(read)+'. Read only the glossary and depth note.</p>'+
        '<form method="post" action="/authorize"><input type="hidden" name="handle" value="'+escape(page.handle)+'">'+
        '<label>Operator key <input name="operator" type="password" autocomplete="off"></label>'+
        '<button name="decision" value="allow">Allow</button><button name="decision" value="deny">Deny</button></form>',{headers:page.headers});
    }
    if(req.method!=="POST" || req.headers.get("origin")!==url.origin ||
       !/^application\/x-www-form-urlencoded(?:;|$)/i.test(req.headers.get("content-type")||"") ||
       Number(req.headers.get("content-length"))>16384) return denied();
    const form=await req.clone().formData();
    const handle=form.get("handle");
    if(form.get("decision")==="deny"){
      const result=await provider.denyConsent(req,handle);
      return new Response(null,{status:303,headers:result.headers});
    }
    if(form.get("decision")!=="allow" || !(await verified(env.OPERATOR_KEY,form.get("operator")))) return denied();
    const approved=await provider.approveConsent(req,handle,{scope:[read]});
    if(approved.request.redirectUri!==callback) return denied();
    const result=await provider.completeAuthorization({request:approved.request,userId:"training-operator",
      metadata:{scope:read},scope:[read],props:{principal:"training-operator"}});
    approved.headers.set("location",result.redirectTo);
    approved.headers.set("cache-control","no-store");
    approved.headers.set("referrer-policy","no-referrer");
    return new Response(null,{status:303,headers:approved.headers});
  } catch {return denied();}
}};

export default {
  async fetch(req,env,ctx) {
    const origin=env.ISSUER;
    if(!origin || new URL(req.url).origin!==origin || !origin.startsWith("https://") || !env.OPERATOR_KEY) return denied();
    if(new URL(req.url).pathname==="/mcp" && req.headers.has("origin") && req.headers.get("origin")!==origin)
      return denied();
    const provider=new OAuthProvider({
      apiRoute:"/mcp",apiHandler:api,defaultHandler:login,authorizeEndpoint:"/authorize",
      tokenEndpoint:"/token",clientRegistrationEndpoint:"/register",
      clientRegistrationCallback({clientMetadata}) {
        const uris=clientMetadata.redirect_uris;
        // Snowflake registers the identity callback and two complete-secret aliases.
        // Approval remains bound to the exact identity URI, including for DCR clients.
        if(!Array.isArray(uris) || !uris.includes(callback) || uris.length>3 ||
          new Set(uris).size!==uris.length ||
          uris.some(uri=>uri!==callback && !/^https:\/\/(?:[a-z0-9-]+\.)+snowflake(?:computing)?\.com\/oauth\/complete-secret$/.test(uri)))
          return {code:"invalid_redirect_uri"};
      },
      scopesSupported:[read],requiredScopes:[read],accessTokenTTL:120,refreshTokenTTL:3600,
      resourceMetadata:{resource:origin+"/mcp",authorization_servers:[origin]}
    });
    return provider.fetch(req,env,ctx);
  }
};
