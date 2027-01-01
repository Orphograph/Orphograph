const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const {webcrypto,createHash}=require('node:crypto');
const script=fs.readFileSync(process.env.VERIFIER || 'web/verify-js.js','utf8');
function el() {
 return {children:[],listeners:{},style:{},value:'',disabled:false,classList:{add(){},remove(){}},
 get firstChild(){return this.children[0]}, get text(){return this.children.map(x=>typeof x==='string'?x:x.text).join(' ')},
 appendChild(x){this.children.push(x)},removeChild(x){this.children.splice(this.children.indexOf(x),1)},
 addEventListener(k,f){(this.listeners[k]??=[]).push(f)}, fire(k,e={}){for(const f of this.listeners[k]??[])f({preventDefault(){},stopPropagation(){},...e})}};
}
const nextTurn=()=>new Promise(r=>setImmediate(r));
function harness(){
 const by={},get=k=>by[k]??=el(), reads=[], fetches=[], pendingDigests=new Set(), algorithms=[];
 // Keep real WebCrypto, but track the actual promises the verifier started.
 // A scheduled timer is not evidence that a digest or its rendering finished.
 const crypto={subtle:{digest(...args){
  algorithms.push(args[0]);
  const promise=webcrypto.subtle.digest(...args);
  pendingDigests.add(promise);
  promise.then(()=>pendingDigests.delete(promise),()=>pendingDigests.delete(promise));
  return promise;
 }}};
 async function drain(){
  let timer;
  try{
   await Promise.race([(async()=>{
    // FileReader/fetch mocks resolve first; the following turn lets their
    // promise continuations launch digests (and lets stale handlers run).
    do{
     await nextTurn();
     await Promise.allSettled([...pendingDigests]);
     await nextTurn();
    }while(pendingDigests.size);
   })(),new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error("Verifier async work did not finish")),5000)})]);
  }finally{clearTimeout(timer)}
 }
 vm.runInNewContext(script,{window:{crypto,location:{protocol:'https:'}},crypto,
 document:{getElementById:get,createElement:el,createTextNode:x=>({text:String(x)})},
 FileReader:class{readAsArrayBuffer(f){reads.push(this);this.file=f}readAsText(f){reads.push(this);this.file=f}},
 fetch:url=>new Promise((resolve,reject)=>fetches.push({url,resolve,reject}))});
 const file=(name,bytes=name)=>({name,size:Buffer.byteLength(bytes),bytes});
 const receipt=(bytes,id='receipta',sibling=false)=>JSON.stringify({receipt_id:id,hash_hex:createHash('sha256').update(bytes).digest('hex'),...(sibling?{sha512_hex:createHash('sha512').update(bytes).digest('hex')}:{})});
 const select=f=>{get('filePicker').files=f?[f]:[];get('filePicker').fire('change')};
 const paste=v=>{get('receiptPaste').value=v;get('receiptPaste').fire('input')};
 const lookup=id=>{get('fetchId').value=id;get('fetchId').fire('input');get('fetchBtn').fire('click')};
 const verify=()=>get('verifyBtn').fire('click');
 const reset=()=>get('resetBtn').fire('click');
 const finish=i=>{const r=reads[i];r.result=Uint8Array.from(Buffer.from(r.file.bytes)).buffer;r.onload()};
 const fetched=(i,txt)=>fetches[i].resolve({ok:true,text:async()=>txt});
 return {get,reads,fetches,file,receipt,select,paste,lookup,verify,reset,finish,fetched,drain,algorithms};
}
const matches=h=>h.get('result').className==='v-result valid';
async function normal(h,name='A',sibling=true){
 const before=h.algorithms.length;
 h.select(h.file(name));h.paste(h.receipt(name,'receipta',sibling));h.verify();h.finish(h.reads.length-1);await h.drain();
 assert.deepEqual(h.algorithms.slice(before),sibling?['SHA-256','SHA-512']:['SHA-256']);
}
test('unchanged inputs show the selected file and both real WebCrypto matches',async()=>{
 const h=harness();await normal(h);assert(matches(h));assert.match(h.get('result').text,/File A .*SHA-512 match yes/);
});
test('replacing the file while reading never renders an old verdict; next check works',async()=>{
 const h=harness();h.select(h.file('A'));h.paste(h.receipt('A'));h.verify();h.select(h.file('B'));
 const pending=h.get('result').text;h.finish(0);await h.drain();
 assert.deepEqual(h.algorithms,['SHA-256']);assert.equal(h.get('result').className,'v-result pending');
 assert.equal(h.get('result').text,pending);await normal(h,'B');assert(matches(h));
});
test('changing file or receipt clears a completed result',async()=>{
 const h=harness();await normal(h);h.select(h.file('B'));assert.equal(h.get('result').className,'v-result pending');
 await normal(h);h.paste(h.receipt('B'));assert.equal(h.get('result').className,'v-result pending');
});
test('reset ignores old file read error and keeps verify disabled',async()=>{
 const h=harness();h.select(h.file('A'));h.paste(h.receipt('A'));h.verify();h.reset();
 const pending=h.get('result').text;h.reads[0].onerror();await h.drain();
 assert.equal(h.get('result').text,pending);assert.equal(h.get('result').className,'v-result pending');assert.equal(h.get('verifyBtn').disabled,true);
});
test('out-of-order lookups keep last requested receipt and ignore abandoned error',async()=>{
 const h=harness();h.lookup('first');h.lookup('second');h.fetched(1,h.receipt('B','second'));await h.drain();h.fetched(0,h.receipt('A','first'));await h.drain();
 assert.match(h.get('receiptPaste').value,/"second"/);h.lookup('third');h.paste(h.receipt('C','manual'));h.fetches[2].reject(Error('stale'));await h.drain();assert.equal(h.get('fetchStatus').text,'');assert.match(h.get('receiptPaste').value,/"manual"/);
});
test('manual receipt wins over a pending receipt file read',async()=>{
 const h=harness(),p=h.get('receiptPicker');p.files=[h.file('old.json')];p.fire('change');h.paste(h.receipt('B','manual'));
 h.reads[0].result=h.receipt('A','older');h.reads[0].onload();assert.match(h.get('receiptPaste').value,/"manual"/);
});
test('new receipt supersedes a running verification; genuine changed bytes still mismatch',async()=>{
 const h=harness();h.select(h.file('A'));h.paste(h.receipt('A'));h.verify();h.paste(h.receipt('B'));h.verify();h.finish(0);h.finish(1);await h.drain();
 assert.equal(h.get('result').className,'v-result mismatch');assert.match(h.get('result').text,/does not correspond/);
});
test('a late old verification cannot overwrite the newer mismatch',async()=>{
 const h=harness();h.select(h.file('A'));h.paste(h.receipt('A'));h.verify();h.paste(h.receipt('B'));h.verify();
 h.finish(1);await h.drain();assert.equal(h.get('result').className,'v-result mismatch');
 const mismatch=h.get('result').text;h.finish(0);await h.drain();
 assert.deepEqual(h.algorithms,['SHA-256','SHA-256']);
 assert.equal(h.get('result').className,'v-result mismatch');assert.equal(h.get('result').text,mismatch);
});
test('reset ignores a pending successful receipt lookup',async()=>{
 const h=harness();h.lookup('first');h.reset();h.fetched(0,h.receipt('A','first'));await h.drain();assert.equal(h.get('receiptPaste').value,'');
});
