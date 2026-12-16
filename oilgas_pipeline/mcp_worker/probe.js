// The client deliberately stops at the consent redirect. No code is sent to a third party.
import {randomBytes,createHash} from "node:crypto";
import {readFileSync} from "node:fs";

const callback="https://identity.snowflake.com/oauth2/callback";
const tools=JSON.parse(readFileSync(new URL("./tools.json",import.meta.url)));
const scope="dev:training:read";
const check=(ok,stage)=>{if(!ok) throw new Error("failed "+stage)};
const nonce=()=>randomBytes(32).toString("base64url");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));

export async function probe(origin,secret,send,expiry=true,expectDrift=false) {
  const resource=origin+"/mcp";
  const request=(path,options={})=>send(origin+path,{signal:AbortSignal.timeout(20000),...options,redirect:"manual"});
  const post=(path,form,headers={})=>request(path,{method:"POST",body:new URLSearchParams(form).toString(),
    headers:{"content-type":"application/x-www-form-urlencoded",...headers}});
  const mcp=(token,method="tools/list",params={},id=1)=>request("/mcp",{method:"POST",headers:{
    "content-type":"application/json",accept:"application/json, text/event-stream",
    ...(token?{authorization:"Bearer "+token}:{})},body:JSON.stringify({jsonrpc:"2.0",id,method,params})});
  check((await mcp(null)).status===401,"anonymous denial");
  check((await mcp(nonce())).status===401,"invalid bearer");
  const discovery=await (await request("/.well-known/oauth-authorization-server")).json();
  check(discovery.registration_endpoint===origin+"/register" && discovery.issuer===origin,"issuer discovery");
  const register=uri=>request("/register",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({client_name:"V3 consent verification",token_endpoint_auth_method:"none",
      grant_types:["authorization_code","refresh_token"],response_types:["code"],redirect_uris:[uri]})});
  check((await register(origin+"/elsewhere")).status===400,"foreign redirect rejection");
  const client=await (await register(callback)).json();
  check(client.client_id,"DCR");
  const verifier=nonce(),state=nonce();
  const params=new URLSearchParams({response_type:"code",redirect_uri:callback,client_id:client.client_id,
    scope,state,resource,code_challenge_method:"S256",code_challenge:createHash("sha256").update(verifier).digest("base64url")});
  for (const [name,value] of [["resource",origin+"/other"],["scope","other:scope"],["state",""]]) {
    const bad=new URLSearchParams(params);
    bad.set(name,value);
    const rejection=await request("/authorize?"+bad);
    check([400,403].includes(rejection.status),"authorization "+name+" rejection");
  }
  const page=await request("/authorize?"+params);
  check(page.status===200,"consent page "+page.status);
  const handle=(await page.text()).match(/name="handle" value="([^"]+)"/)?.[1];
  check(handle,"consent handle");
  const cookie=page.headers.get("set-cookie").split(";")[0];
  const consent=key=>post("/authorize",{handle,operator:key,decision:"allow"},{cookie,origin});
  check((await consent(nonce())).status===403,"operator denial");
  const allowed=await consent(secret);
  check(allowed.status===303,"consent "+allowed.status);
  const redirect=new URL(allowed.headers.get("location"));
  check(redirect.origin+redirect.pathname===callback && redirect.searchParams.get("state")===state,"redirect binding");
  const token=await post("/token",{code:redirect.searchParams.get("code"),grant_type:"authorization_code",
    redirect_uri:callback,code_verifier:verifier,client_id:client.client_id,resource});
  const initial=await token.json();
  check(initial.access_token && initial.expires_in && initial.refresh_token,"token exchange "+token.status);
  for (const [header,value,status] of [["origin","https://other.invalid",403],["mcp-protocol-version","unsupported",400]]) {
    const denied=await request("/mcp",{method:"POST",headers:{[header]:value,"content-type":"application/json",
      authorization:"Bearer "+initial.access_token},body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/list"})});
    check(denied.status===status,"MCP "+header+" rejection");
  }
  check((await (await mcp(initial.access_token,"initialize",{protocolVersion:"2025-06-18"})).json()).result?.capabilities?.tools,"initialize");
  const listing=await (await mcp(initial.access_token)).json();
  if (expectDrift) {
    check(listing.error?.code===-32003 && !listing.result,"changed tool listing");
    const stale = await (await mcp(initial.access_token,"tools/call",
      {name:"lookup_glossary",arguments:{term:"TVD"}})).json();
    check(stale.error?.code===-32003 && !stale.result,"cached tool denied");
    const revoked=await post("/token",{client_id:client.client_id,token:initial.access_token,token_type_hint:"access_token"});
    check(revoked.ok && (await mcp(initial.access_token)).status===401,"drift token revoked");
    return {discoveryDenied:true,cachedCallDenied:true,revoked:true};
  }
  check(JSON.stringify(listing.result?.tools)===JSON.stringify(tools.map(x=>x.contract)),"contracts");
  for (const [name,args] of [["unlisted",{}],["lookup_glossary",{term:"TVD",extra:true}]]) {
    const rejected=await (await mcp(initial.access_token,"tools/call",{name,arguments:args})).json();
    check(rejected.error?.code===-32602 && !rejected.result,"contract rejection");
  }
  if(expiry) {
    const signal=AbortSignal.timeout(1);
    let timedOut=false;
    try {
      await request("/mcp",{method:"POST",signal,headers:{"content-type":"application/json",authorization:"Bearer "+initial.access_token},
        body:JSON.stringify({jsonrpc:"2.0",id:2,method:"tools/call",params:{name:"get_reference",arguments:{doc_id:"depth-v1"}}})});
    } catch(e) { timedOut=e.name==="TimeoutError" && signal.aborted; }
    check(timedOut,"transport deadline");
  }
  for(const {contract,values} of tools) {
    const [key]=contract.inputSchema.required;
    for(const [arg,value] of Object.entries(values)){
      const result=await (await mcp(initial.access_token,"tools/call",{name:contract.name,arguments:{[key]:arg}})).json();
      check(result.id===1 && result.jsonrpc==="2.0" && !result.error &&
        result.result?.isError===false && result.result.content.length===1 &&
        result.result.content[0].type==="text" && result.result.content[0].text===value,contract.name);
    }
  }
  if(expiry) {
    await sleep(1000*(initial.expires_in+1));
    check((await mcp(initial.access_token)).status===401,"expiry");
  }
  const refresh=await (await post("/token",{grant_type:"refresh_token",client_id:client.client_id,
    refresh_token:initial.refresh_token,resource})).json();
  check(refresh.access_token && (await mcp(refresh.access_token)).ok,"refresh");
  const revoked=await post("/token",{client_id:client.client_id,token:refresh.access_token,token_type_hint:"access_token"});
  check(revoked.ok,"revocation");
  check((await mcp(refresh.access_token)).status===401,"revoked bearer");
  return {discovery:true, tools:tools.map(t=>t.contract.name), denial:true, invalidArguments:true, unlistedDenied:true, clientDeadline:expiry, expiry, revocation:true};
}

if(process.argv[1]?.endsWith("probe.js")) {
  let key="";
  for await(const chunk of process.stdin)key+=chunk;
  const url=new URL(process.argv[2]);
  const approved=readFileSync(new URL("./wrangler.local.toml",import.meta.url),"utf8").match(/^ISSUER = "([^"]+)"\r?$/m)?.[1];
  check(process.argv[2]===url.origin && url.origin===approved &&
    /^https:\/\/oilgas-training-mcp\.[a-z0-9-]+\.workers\.dev$/.test(url.origin),"worker origin");
  console.log(await probe(url.origin,key.trim(),fetch,process.argv[3]!=="drift",process.argv[3]==="drift"));
}
