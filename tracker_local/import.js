"use strict";
const el = id => document.getElementById(id);
const send = (type, fields = {}) => parent.postMessage({isStreamlitMessage:true,type:"streamlit:"+type,...fields},location.origin);
const resize = () => send("setFrameHeight",{height:document.documentElement.scrollHeight});
const norm = v => String(v ?? "").trim().toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g,"");
let pendingRequest, config, localRows=[], safeRows=[], generation=0;
addEventListener("message", e => {
  if(e.origin!==location.origin || e.source!==parent || e.data.type!=="streamlit:render") return;
  config=e.data.args; el("files").disabled=false;
  if(pendingRequest && config.rejected===pendingRequest){
    pendingRequest=null;
    el("send").disabled=!safeRows.length;
  }
  resize();
});
send("componentReady",{apiVersion:1});
new ResizeObserver(resize).observe(document.body);
function modality(value){
  const t=[...new Set(String(value).toUpperCase().split(/[\\/;,\s]+/).filter(x=>x && !["OT","SR"].includes(x)))];
  if(t.includes("DO")) return t.length===1?"DO":"DO — conferir";
  const mg=x=>["MG","MMG","MAMOGRAFIA"].includes(x);
  if(t.some(mg)) return t.every(mg)?"MG":"MG — conferir";
  if(!t.length || !t.every(x=>["DX","CR","CT"].includes(x))) return null;
  return t.includes("CT")?(t.length===1?"TC":"TC/RX — conferir"):"RX";
}
function dateText(sheet,row,col,sheetDate1904){
  const c=sheet[XLSX.utils.encode_cell({r:row,c:col})];
  if(!c) return "";
  if(c.t==="n" && (c.v%1!==0 || /[hHsS]/.test(c.z||''))) return XLSX.SSF.format("dd/mm/yyyy hh:mm:ss",c.v,{date1904:!!sheetDate1904});
  const raw=String(c.w ?? c.v ?? "").trim();
  const m=raw.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})[ ,T]+(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if(m) return m[1].padStart(2,"0")+"/"+m[2].padStart(2,"0")+"/"+m[3]+" "+m[4].padStart(2,"0")+":"+m[5]+":"+(m[6]||"00");
  return /^\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d)?$/.test(raw)?raw:"";
}
async function deviceKey(){
  let seed=localStorage.getItem("help_tracker_device_v1");
  if(!seed){seed=crypto.randomUUID()+crypto.randomUUID();localStorage.setItem("help_tracker_device_v1",seed);}
  return crypto.subtle.importKey("raw",new TextEncoder().encode(seed),{name:"HMAC",hash:"SHA-256"},false,["sign"]);
}
async function parseFiles(files){
  const key=await deviceKey(), out=[], local=[], seen=new Set(), counts=new Map();
  let skipped=0, duplicates=0, sources=0;
  const known=new Map(config.doctors.map(x=>[norm(x),x]));
  const first=new Map();
  for(const name of config.doctors.filter(x=>x.includes(" "))){
    const token=norm(name).split(" ")[0];first.set(token,first.has(token)&&first.get(token)!==name?null:name);
  }
  async function readSheet(name,bytes){
    if(bytes.byteLength>30000000) throw Error("Planilha maior que 30 MB.");
    let options={type:"array",cellHTML:false,cellFormula:false,cellNF:true,raw:true};
    let input=bytes;
    if(/\.csv$/i.test(name)){
      try{input=new TextDecoder("utf-8",{fatal:true}).decode(bytes);}catch{input=new TextDecoder("windows-1252").decode(bytes);}
      options.type="string";
    }
    const wb=XLSX.read(input,options), sheet=wb.Sheets[wb.SheetNames[0]];
    const rows=XLSX.utils.sheet_to_json(sheet,{header:1,raw:false,defval:"",blankrows:true});
    const headers=(rows.shift()||[]).map(norm);
    const idx=k=>headers.indexOf(k);
    if(["nome do paciente","prioridade","data do exame","modalidade","descricao do exame"].some(k=>idx(k)<0))throw Error("Colunas obrigatórias ausentes.");
    const occurrence=new Map();sources++;
    for(const [i,row] of rows.entries()){
      const get=k=>String(row[idx(k)]??"").trim();
      const mod=modality(get("modalidade"));if(!mod){skipped++;continue;}
      const rawDate=get("data do exame"), person=get("nome do paciente"), id=get("id"), accession=get("accession nº"), exam=get("descricao do exame");
      const original=get("realizante"), n=norm(original);
      const destination=/^(tele|tele[ -]?laudos?|telerradiologia)$/.test(n)?"Tele":/^(repassad[oa]|repasse)$/.test(n)?"Repasse":null;
      const doctor=destination || (!n?"":known.get(n)||(!n.includes(" ") && first.get(n))||"Conferir realizante");
      const rawPriority=norm(get("prioridade"));
      const priority=rawPriority==="sem prioridade"?"":config.priorities.includes(rawPriority)?rawPriority:"conferir";
      const identity=JSON.stringify([id,accession,person,exam,mod,rawDate]);
      const seq=(occurrence.get(identity)||0)+1;occurrence.set(identity,seq);
      const exact=JSON.stringify([identity,seq,original,rawPriority,get("modalidade")]);
      if((id||accession) && seen.has(exact)){duplicates++;continue;}
      seen.add(exact);
      const ordinal=(counts.get(identity)||0)+1;counts.set(identity,ordinal);
      const sig=await crypto.subtle.sign("HMAC",key,new TextEncoder().encode(JSON.stringify([identity,ordinal])));
      const ref=Array.from(new Uint8Array(sig).slice(0,16),v=>v.toString(16).padStart(2,"0")).join("");
      const date=dateText(sheet,i+1+XLSX.utils.decode_range(sheet["!ref"]).s.r,idx("data do exame")+XLSX.utils.decode_range(sheet["!ref"]).s.c,wb.Workbook?.WBProps?.date1904);
      out.push({ref,modalidade:mod,prioridade:priority,realizacao:date,realizante:doctor});
      local.push([ref.slice(0,12),person,id,accession,exam,rawDate,original]);
    }
  }
  for(const f of files){
    if(f.size>100000000) throw Error("Arquivo maior que 100 MB.");
    const bytes=new Uint8Array(await f.arrayBuffer());
    if(!/\.zip$/i.test(f.name)){await readSheet(f.name,bytes);continue;}
    const zip=await JSZip.loadAsync(bytes);
    const entries=Object.values(zip.files).filter(e=>!e.dir&&!/(^|\/)(__MACOSX|[.]_)/.test(e.name)&&/\.(csv|xlsx?)$/i.test(e.name));
    if(!entries.length||entries.reduce((n,e)=>n+e._data.uncompressedSize,0)>100000000||entries.some(e=>e._data.uncompressedSize>30000000))throw Error("ZIP vazio ou acima do limite.");
    for(const e of entries)await readSheet(e.name,await e.async("uint8array"));
  }
  return {out,local,skipped,duplicates};
}
function mapUnknownDoctors(){
  const panel=el("mapping");
  panel.replaceChildren();
  const unknown=new Map();
  safeRows.forEach((row,i)=>{
    if(row.realizante!=="Conferir realizante")return;
    const name=localRows[i][6];
    if(!unknown.has(name))unknown.set(name,[]);
    unknown.get(name).push(i);
  });
  for(const [name,indices] of unknown){
    const label=document.createElement("label"), select=document.createElement("select");
    label.append(document.createTextNode("Realizante no arquivo: "+name+" · vincular a "));
    for(const value of ["Conferir realizante",...config.doctors.filter(n=>n && n!=="Conferir realizante")]){
      select.add(new Option(value,value));
    }
    select.onchange=()=>indices.forEach(i=>{safeRows[i].realizante=select.value;});
    label.append(select);panel.append(label,document.createElement("br"));
  }
}
function review(){
  const query=norm(el("search").value), table=document.createElement("table");
  for(const [i,row] of [["Referência","Paciente","ID","Acesso","Exame","Realização","Realizante"],...localRows.filter(r=>r.some(v=>norm(v).includes(query))).slice(0,100)].entries()){
    const tr=table.insertRow();for(const value of row){const cell=document.createElement(i?"td":"th");cell.textContent=value;tr.append(cell);}
  }
  el("table").replaceChildren(table);
}
el("search").oninput=review;
el("files").onchange=async()=>{
  const version=++generation; safeRows=[];localRows=[];el("mapping").replaceChildren();el("review").hidden=true;el("table").replaceChildren();el("send").disabled=true;
  el("status").textContent="Lendo no navegador…";
  try{
    const data=await parseFiles([...el("files").files]);if(version!==generation)return;
    localRows=data.local;safeRows=data.out;mapUnknownDoctors();review();el("review").hidden=!localRows.length;el("send").disabled=!safeRows.length;
    el("status").textContent=safeRows.length+" exames · "+data.skipped+" fora do escopo · "+data.duplicates+" repetições consolidadas.";
  }catch{if(version===generation)el("status").textContent="Falha na leitura local. Confira o formato, as colunas e os limites da planilha ou do ZIP.";}
};
el("send").onclick=()=>{
  if(!safeRows.length)return;
  el("send").disabled=true;
  pendingRequest=crypto.randomUUID();
  send("setComponentValue",{dataType:"json",value:{request:pendingRequest,records:safeRows}});
};

