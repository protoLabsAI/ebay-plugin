// Run from the protoAgent checkout. The browser only sees intercepted fixture HTML.
const assert=require('node:assert/strict'),{chromium}=require(require.resolve('playwright',{paths:[process.cwd()]})),root=require('node:path').resolve(__dirname,'..')
const scripts=JSON.parse(require('child_process').execFileSync('.venv/bin/python',['-I','-c',`import sys,json,importlib.util
spec=importlib.util.spec_from_file_location('ebay_plugin',sys.argv[1])
sys.modules['ebay_plugin']=importlib.util.module_from_spec(spec)
from ebay_plugin.draft_policies import editor_script as edit
print(json.dumps({k:edit(k.replace("append","photo").replace("whole","verify").replace("keep","settings"),["123456","abc","kit","Ground","No returns",k not in ("verify","whole"),"02111","Boston, MA",[2,0,12,9,6] if k=="whole" else [1,8,12,9,6],"42.99","1",k in ("keep","photo","append")],["png","aGk="] if k in ("photo","append") else None,["old"] if k=="append" else []) for k in ['settings','shipping','verify','keep','photo','whole','append']}))`,root+'/__init__.py']))
;(async()=>{const browser=await chromium.launch({headless:true})
try{const page=await browser.newPage()
await page.route('**/*',r=>r.fulfill({contentType:'text/html',body:'<html><body></body></html>'}))
await page.goto('https://www.ebay.com/lstng?mode=AddItem&draftId=123456')
const reset=async()=>page.evaluate(()=>{
const field=(name,value='')=>'<input name="'+name+'" value="'+value+'">'
const combo=(name,want)=>'<div class="combobox">'+field(name)+'<div role="option" id="'+name+'">'+want+' (10 listings)</div></div>'
document.body.innerHTML='<div>Buy It Now</div>'+field('customLabel','abc')+field('title','kit')+field('quantity','1')+field('price')+
'<button aria-label="Your settings - edit">Edit</button><div role="dialog" hidden>'+combo('returnsPolicyId','No returns')+field('itemLocationCountry','United States')+field('itemLocation')+field('itemLocationCityState')+'<button>Done</button></div>'+combo('shippingPolicyId','Ground')+
['majorWeight','minorWeight','packageLength','packageWidth','packageDepth'].map(x=>field(x)).join('')+'<button type="button" aria-label="Save for later">Save for later</button>'
const [open,done,save]=document.querySelectorAll('button'),dialog=document.querySelector('[role=dialog]')
open.onclick=()=>dialog.hidden=false;done.onclick=()=>dialog.hidden=true;window.saves=0;save.onclick=()=>window.saves++
document.querySelector('[name=itemLocation]').onchange=()=>document.querySelector('[name=itemLocationCityState]').value='Boston, MA'
for(const input of document.querySelectorAll('.combobox input'))input.onkeydown=e=>{
if(e.key==='ArrowDown'){input.setAttribute('aria-expanded','true');input.setAttribute('aria-activedescendant',input.name);input.value=input.nextSibling.textContent}
if(e.key==='Enter')input.setAttribute('aria-expanded','false')}
})
const call=k=>page.evaluate(scripts[k]),saves=()=>page.evaluate(()=>window.saves)
await reset()
// A price edit can replace the preferences button while the page rerenders.
await page.evaluate(()=>{
 const button=document.querySelector('button[aria-label="Your settings - edit"]')
 document.querySelector('[name=price]').onchange=()=>{
   button.remove()
   setTimeout(()=>document.body.append(button),450)
 }
})
assert.deepEqual(await call('settings'),{attempted:true});assert.equal(await saves(),1)
await reset()
await page.evaluate(()=>{
 const button=document.querySelector('button[aria-label="Your settings - edit"]')
 document.body.append(button.cloneNode(true))
})
assert.ok((await call('settings')).error);assert.equal(await saves(),0)
await reset()
await page.evaluate(()=>document.getElementById('shippingPolicyId').textContent='Other')
assert.deepEqual(await call('settings'),{attempted:true});assert.equal(await saves(),1)
assert.ok((await call('shipping')).error);assert.equal(await saves(),1)
await page.evaluate(()=>document.getElementById('shippingPolicyId').textContent='Ground')
assert.deepEqual(await call('shipping'),{attempted:true});assert.equal(await saves(),2)
assert.deepEqual(await call('shipping'),{unchanged:true});assert.equal(await saves(),2)
const report=await page.evaluate(scripts.verify.replace('document.hasFocus()','false'))
for(const k of ['shipping_match','return_match','ship_from_verified','package_verified','price_match','quantity_match','fixed_price'])assert.equal(report[k],true,k)
await page.evaluate(()=>{
 document.querySelector('[name=majorWeight]').value='2'
 document.querySelector('[name=minorWeight]').value=''
})
const whole=()=>page.evaluate(scripts.whole.replace('document.hasFocus()','false'))
assert.equal((await whole()).package_verified,true)
assert.deepEqual((await whole()).missing_package_fields,[])
await page.evaluate(()=>document.querySelector('[name=majorWeight]').value='')
assert.equal((await whole()).package_verified,false)
assert.equal((await whole()).missing_package_fields.length,2)
await reset()
for(const [field,val] of [['customLabel','wrong'],['price','49.89'],['quantity','4'],['returnsPolicyId','Different'],['itemLocation','90210']]){
 await reset();await page.evaluate(([key,v])=>document.getElementsByName(key)[0].value=v,[field,val])
 assert.ok((await call('settings')).error,field);assert.equal(await saves(),0)}
await reset();assert.ok((await call("keep")).error);assert.equal(await saves(),0)
await page.evaluate(()=>document.getElementsByName('price')[0].value='42.99')
assert.deepEqual(await call('keep'),{attempted:true});assert.equal(await saves(),1)
await reset()
await page.evaluate(()=>{
 document.querySelector('[name=price]').value='42.99'
 document.body.insertAdjacentHTML('beforeend','<input type="file" id="fehelix-uploader" accept="image/*"><span class="clipped">0 out of 25 photos or videos uploaded</span>')
 window.uploads=0
 document.getElementById('fehelix-uploader').onchange=e=>{
   if(e.target.files.length===1 && e.target.files[0].type==='image/png'){
     window.uploads++
     document.querySelector('.clipped').textContent="1 out of 25 photos or videos uploaded"
     document.body.insertAdjacentHTML('beforeend','<button aria-label="Edit or view photo 1">Photo</button>')
   }
 }
})
assert.deepEqual(await call('photo'),{attempted:true})
assert.equal(await saves(),1)
assert.ok((await call('photo')).error)
assert.equal(await page.evaluate(()=>window.uploads),1)
assert.equal((await page.evaluate(scripts.verify.replace('document.hasFocus()','false'))).photo_count,1)
assert.equal(await saves(),1)
await reset()
await page.evaluate(()=>document.querySelector('[name=price]').value='42.99')
assert.ok((await call('photo')).error)
assert.equal(await saves(),0)
await page.evaluate(()=>{
  document.body.insertAdjacentHTML('beforeend','<input type="file" id="fehelix-uploader" accept="image/*"><span class="clipped">1 out of 25 photos or videos uploaded</span><button aria-label="Edit or view photo 1"><img src="https://i.ebayimg.com/images/g/other/s.jpg"></button>')
  document.querySelector('input[type=file]').onchange=()=>{
    document.querySelector('.clipped').textContent="2 out of 25 photos or videos uploaded"
    document.body.insertAdjacentHTML('beforeend','<button aria-label="Edit or view photo 2"><img src="https://i.ebayimg.com/images/g/new/s.jpg"></button>')
  }
})
assert.ok((await call('append')).error)
await page.evaluate(()=>document.querySelector('img').src="https://i.ebayimg.com/images/g/old/s.jpg")
assert.deepEqual(await call('append'),{attempted:true})
assert.equal(await saves(),1)
assert.deepEqual((await page.evaluate(scripts.verify.replace('document.hasFocus()','false'))).gallery,['old','new'])
console.log('PASS append, original cover, changed gallery,  first photo, duplicate protection, synthetic hidden draft controls, separate saves, retry, price, package, verification and five conflict guards')
} finally {await browser.close()}})()
