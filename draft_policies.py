"""Fill blank business policies only on an identified, unpublished Seller Hub draft."""

import json
import re

from . import background

_EDITOR = r"""(async () => {
    const [id, sku, title, shipping, returns, apply, postal, place, packed,mode,price,quantity,requireExisting,image,oldPhotos] = INPUT;
    const one = (root, selector) => {
        const nodes = root.querySelectorAll(selector);
        return nodes.length === 1 ? nodes[0] : null;
    };
    const input = name => one(document, 'input[name="'+name+'"]');
    const norm = text => text.replace(/\s+/g,' ').trim();
    const valid = () => {
        const u = new URL(location.href);
        return u.origin === "https://www.ebay.com" && u.pathname === "/lstng" &&
            u.searchParams.get("mode") === "AddItem" && u.searchParams.get("draftId") === id &&
            document.hasFocus() === apply && input("customLabel")?.value === sku && input("title")?.value === title &&
            !!one(document, 'button[aria-label="Save for later"]');
    };
    const pause = ms => new Promise(resolve => setTimeout(resolve,ms));
    const wait = async test => {
        for (let i=0; i<12; i++) {
            if (test()) return true;
            await pause(100);
        }
        return false;
    };
    let uploadStarted=false;
    const stop=error=>mode==='photo' ? {error,upload_started:uploadStarted} : {error};
    if (!valid()) return stop("Could not confirm the unpublished draft in the editor.");
    const clean = s => norm(s).replace(/ \(\d[\d,]* listings?\)$/i,'');
    function field(name, wanted) {
        const control = input(name);
        const box = control?.closest('.combobox');
        if (!box || control.disabled) return {};
        const options = [...box.querySelectorAll('[role=option]')].filter(
            e=>clean(e.textContent) === norm(wanted) && e.getAttribute('aria-disabled')!=='true');
        return {control, option:options.length===1 ? options[0] : null,
                selected:clean(control.value) === norm(wanted), blank:!norm(control.value)};
    }
    const ship = () => field('shippingPolicyId',shipping);
    const ret = () => field('returnsPolicyId',returns);
    const zip = () => input('itemLocation');
    const city = () => input('itemLocationCityState')?.value.trim();
    const us = () => input('itemLocationCountry')?.value === 'United States';
    const originMatches = () => !!(postal && us() && zip()?.value === postal && city() &&
        (!place || norm(city()).toUpperCase() === norm(place).toUpperCase()));
    const fields = ['majorWeight','minorWeight','packageLength','packageWidth','packageDepth'];
    const same = (name,i) => (input(name)?.value !== '' && Number(input(name)?.value) === packed[i]) ||
        (i < 2 && packed[i] === 0 && input(name)?.value === '' &&
         packed[1-i] > 0 && Number(input(fields[1-i])?.value) === packed[1-i]);
    const packOK = () => !!packed && fields.every(same);
    const conflict = () => packed && fields.some((name,i)=>!input(name) || (input(name).value && !same(name,i)));
    const report = (s,r) => ({
        package_verified:packOK(),
        ship_from_configured:!!postal, ship_from_verified:originMatches(),
        missing_ship_from:!zip()?.value || !city(),
        shipping_match:!!s.selected, return_match:!!r.selected,
        shipping_available:!!s.option, return_available:!!r.option,
        conflict:[s,r].some(f=>f.control && !f.blank && !f.selected),
        missing_package_fields:fields
            .filter(name=>!input(name)?.value)
    });
    async function choose(get) {
        if (get().selected) return true;
        if (!valid() || !get().blank || !get().option) return false;
        const {control} = get();
        control.focus();
        await pause(120);
        const key = (key, keyCode) => control.dispatchEvent(
            new KeyboardEvent('keydown',{key,code:key,keyCode,bubbles:true,cancelable:true}));
        for (let n=0; n<50; n++) {
            if (!valid() || get().control !== control || !get().option) return false;
            key('ArrowDown',40);
            await pause(50);
            const {option,selected} = get();
            if (control.getAttribute('aria-expanded') !== 'true' || !option?.id) return false;
            if (control.getAttribute('aria-activedescendant') !== option.id) continue;
            if (!valid() || !selected || !option.getClientRects().length) return false;
            key('Enter',13);
            await pause(100);
            control.blur();
            return wait(()=>get().selected && get().control.getAttribute('aria-expanded')==='false');
        }
        return false;
    }
    async function fill(control, value) {
        if (!valid() || !control || control.disabled || control.readOnly || control.value) return false;
        control.focus();
        control.value = String(value);
        control.dispatchEvent(new Event('input',{bubbles:true}));
        control.dispatchEvent(new Event('change',{bubbles:true}));
        await pause(100);
        control.blur();
        return true;
    }

    const readPrice=()=>input("price")?.value?.trim();
    const matches=()=>!!readPrice() && Number(readPrice().replaceAll(",",""))===Number(price);
    const fixed=()=>document.body.innerText.split(/\n/).some(x=>norm(x)==="Buy It Now");
    const qty=()=>input("quantity")?.value===quantity;
    const photoCount=()=>{
        const counters=[...document.querySelectorAll('.clipped')].map(el=>
            norm(el.textContent).match(/^(\d+) out of \d+ photos or videos uploaded$/i)).filter(Boolean);
        const photos=document.querySelectorAll('button[aria-label^="Edit or view photo "]').length;
        return counters.length===1 && Number(counters[0][1])===photos ? photos : null;
    };
    // Existing photos must remain in their original order, including the cover.
    const gallery=()=>{
        const ids=[...document.querySelectorAll('button[aria-label^="Edit or view photo "]')].map(b=>{
            const src=one(b,'img')?.src || '';
            return src.match(/^https:\/\/i\.ebayimg\.com\/(?:images\/g\/|00\/s\/[a-zA-Z0-9_+=-]+\/z\/)([a-zA-Z0-9_~-]+)\//)?.[1];
        });
        return ids.length===photoCount() && ids.every(Boolean) && new Set(ids).size===ids.length ? ids : null;
    };
    const preserves=()=>oldPhotos.every((key,i)=>gallery()?.[i]===key);
    const summary=()=>({
        gallery:gallery(),
        photo_count:photoCount(), quantity_in_editor:input("quantity")?.value,
        package_values: Object.fromEntries(fields.map(name=>[name,input(name)?.value??null])),
        ...report(ship(),ret()),
        missing_package_fields:fields.filter((name,i)=>!input(name)?.value &&
          !(i<2 && input(name)?.value==='' && Number(input(fields[1-i])?.value)>0)),
        price_in_editor:readPrice()??null, price_match:matches(), quantity_match:qty(),
        fixed_price:fixed(),shipping_policy:ship().control?.value??null, return_policy:ret().control?.value??null
    });
    if(apply && (!fixed() || !qty()))return stop('Check Buy It Now and quantity first.');
    if(apply && (readPrice()!=='' || requireExisting) && !matches())return stop('Existing or unavailable item price. Review without overwriting.');
    if(mode==='photo'){
        if(!apply || !requireExisting || !matches() || !image)return stop("Verify the existing price before a photo edit.");
        const uploader=()=>one(document,'input#fehelix-uploader[type=file]');
        const readyForPhoto=()=>valid() && fixed() && qty() && matches() && photoCount()===oldPhotos.length && preserves() &&
            uploader()?.accept.includes("image/") && !uploader().disabled && !uploader().files.length;
        if(!readyForPhoto())return stop("Cannot confirm the original photo gallery. No upload.");
        await pause(500);
        if(!readyForPhoto())return stop("Photo gallery or draft changed. No upload.");
        const [ext,encoded]=image;
        const bytes=Uint8Array.from(atob(encoded), c=>c.charCodeAt(0));
        const transfer=new DataTransfer();
        transfer.items.add(new File([bytes],"photo."+ext,{type:ext==="jpg"?"image/jpeg":"image/png"}));
        const file=uploader();
        uploadStarted=true;
        file.files=transfer.files;
        file.dispatchEvent(new Event("change",{bubbles:true}));
        for(let i=0;i<28 && valid() && photoCount()!==oldPhotos.length+1;i++)await pause(200);
        if(photoCount()!==oldPhotos.length+1)return stop("Upload uncertain. Reopen before any further action.");
    }else if(mode==='shipping'){
        if(!matches())return stop('Check price before shipping.');
        const before=ship();
        if(!before.selected && (!before.blank || !before.option))return stop("Shipping missing, different or ambiguous. Check configured name.");
        if(packed && conflict())return stop("Package fields differ or are missing. Check existing measurements.");
        if(before.selected && (!packed || packOK()))return {unchanged:true};
        if(!await choose(ship))return stop("Could not select shipping on the reopened draft.");
        if(packed){
            for(const [i,name] of fields.entries()){
                if(!same(name,i) && !await fill(input(name),packed[i]))return stop('Check package measurements.');
            }
        }
        if(!ship().selected || (packed && !packOK()))return stop("Check shipping and package.");
    }else{
        const blankPrice=readPrice()==='';
        if(mode==='settings' && blankPrice){
            if(!await fill(input('price'),price) || !matches())return stop("Blank price could not be filled.");
        }
        // Price edits can temporarily remove or duplicate the settings control.
        const settingsButton = () => one(document,'button[aria-label="Your settings - edit"]');
        const ready = () => valid() && settingsButton()?.disabled === false;
        if (!await wait(ready) || !ready()) return {error:"Cannot locate one enabled draft preferences button."};
        if (apply && (!fixed() || !qty() || !matches())) return stop("Draft changed before opening preferences.");
        settingsButton().click();
        if (!await wait(() => input('returnsPolicyId'))) return {error:"Missing return policy control."};
        const dialog = input('returnsPolicyId').closest('[role=dialog]');
        const done = dialog && [...dialog.querySelectorAll('button')].filter(b=>norm(b.innerText)==='Done');
        if (done?.length !== 1) return {error:"Cannot confirm the return policy dialog."};

        if(!apply)return summary();
        const r=ret();
        if(!blankPrice && r.selected && (!postal || originMatches()))return {unchanged:true};
        if(!r.selected && (!r.blank || !r.option))return stop("Return policy missing, different or ambiguous.");
        if(postal && !originMatches() && (!us() || !zip() || zip().disabled || (zip().value && zip().value!==postal) || city()))
            return stop("Review existing ship-from. Only a blank US origin can be filled.");
        if (postal && !originMatches()) {
            if (!dialog.contains(zip())) return {error:"Missing ZIP field."};
            if (!zip().value) await fill(zip(),postal);
            if (!await wait(originMatches) && place && zip()?.value === postal && !city())
                await fill(input('itemLocationCityState'),place);
            if (!await wait(originMatches)) return {error:"Check ship-from ZIP and city in Settings."};
        }
        if (!await choose(ret) || (postal && !originMatches()) || !valid() || !done[0].isConnected)
            return {error:"Could not select the return policy."};
        done[0].click();
        await pause(250);
        // Only finish the closing dialog's own transitions, which hidden pages can suspend.
        for (const a of dialog.getAnimations({subtree:true})) {
            if (a.effect?.getComputedTiming().endTime < Infinity) a.finish();
        }
        await pause(450);
        const closed = () => !dialog.getClientRects().length;

        if(!await wait(closed))return stop("Preferences dialog did not close.");
    }
    await pause(500);
    const save=one(document,'button[aria-label="Save for later"]');
    if(!valid() || !qty() || !fixed() || !matches() || (mode==='photo' && (photoCount()!==oldPhotos.length+1 || !preserves())) || (mode==='shipping' && (!ship().selected || (packed && !packOK()))) ||
        save?.type !== 'button' || norm(save.innerText)!=='Save for later' || save.disabled)
        return stop("Draft identity, item price, quantity or Save for later could not be verified.");
    save.click();
    return {attempted:true};
})()"""


def configured(cfg):
    return all(isinstance(cfg.get(k), str) and cfg[k].strip() for k in ("draft_shipping_policy", "draft_return_policy"))


def editor_script(mode, values, image=None, old_photos=()):
    """Build a single safely encoded argument vector for the draft editor."""
    if mode not in {"settings", "shipping", "verify", "photo"} or values[5] != (mode != "verify"):
        raise ValueError("Unexpected editor action.")
    return _EDITOR.replace("INPUT", json.dumps([*values[:9], mode, *values[9:], image, old_photos]), 1)


def check(
    profile,
    draft_id,
    sku,
    title,
    shipping,
    returns,
    apply,
    postal="",
    place="",
    packed=None,
    *,
    mode="settings",
    price="",
    quantity="",
    image=None,
    old_photos=(),
    keep=False,
):
    if not re.fullmatch(r"[0-9]{5,22}", str(draft_id)):
        raise ValueError("Expected a numeric Seller Hub draft ID.")
    url = f"https://www.ebay.com/sl/list?mode=AddItem&draft_id={draft_id}"
    values = [str(draft_id), sku, title, shipping, returns, apply, postal, place, packed, price, quantity, keep]
    script = editor_script(mode if apply else "verify", values, image, old_photos)
    return background._connect(profile, url, script, 4, draft_edit=apply)


def package(packed_oz, package_inches):
    if packed_oz == 0 and package_inches is None:
        return None
    if (
        type(packed_oz) is not int
        or not 0 < packed_oz <= 9999
        or not isinstance(package_inches, list)
        or len(package_inches) != 3
        or not all(type(n) is int and 0 < n <= 999 for n in package_inches)
    ):
        raise ValueError("Supply positive packed_oz and three positive whole package_inches (length, width, height).")
    return [*divmod(packed_oz, 16), *package_inches]


def reconcile(cfg, sku, title, apply, packed=None, *, price="", quantity=""):
    if not configured(cfg):
        return {"error": "Set both draft business policy names in eBay Settings first."}
    profile = cfg.get("profile")
    shipping = cfg["draft_shipping_policy"].strip()
    returns = cfg["draft_return_policy"].strip()
    postal = str(cfg.get("draft_ship_from_zip") or "").strip()
    place = str(cfg.get("draft_ship_from_city") or "").strip()
    if postal and not re.fullmatch("[0-9]{5}", postal):
        return {"error": "Set a five-digit US draft ship-from ZIP or leave it blank."}
    try:
        match = background.locate_draft(profile, sku, title)
        if match.get("matches") != 1 or not match.get("draftId"):
            return {"error": "Expected exactly one draft row with matching SKU, title and an AddItem link."}
        args = (profile, match["draftId"], sku, title, shipping, returns)

        def read():
            return check(*args, False, postal, place, packed, price=price, quantity=quantity)

        result = read()
        if apply:
            if (
                result.get("error")
                or result.get("conflict")
                or not result.get("quantity_match")
                or not result.get("fixed_price")
            ):
                return {**result, "error": "Review draft identity, quantity, price format and policy conflicts."}
            for field in ("shipping", "return"):
                if not result.get(field + "_match") and not result.get(field + "_available"):
                    return {**result, "error": f"Check the configured {field} policy before editing this draft."}
            # Preserve an operator price even when it differs from the staged price.
            saved = result.get("price_in_editor")
            price = saved or price
            if not re.fullmatch(r"[0-9]+\.[0-9]{2}", price) or float(price) <= 0:
                return {"error": "Cannot verify a positive fixed price."}
            if not saved or not result.get("return_match") or (postal and not result.get("ship_from_verified")):
                attempt = check(*args, True, postal, place, packed, price=price, quantity=quantity, keep=bool(saved))
                if attempt.get("error"):
                    return attempt
                result = read()
            if (
                not result.get("price_match")
                or not result.get("quantity_match")
                or not result.get("return_match")
                or (postal and not result.get("ship_from_verified"))
            ):
                return {**result, "error": "Settings not confirmed after reopening. Check this draft before any edits."}
            if not result.get("shipping_match") or (packed and not result.get("package_verified")):
                attempt = check(
                    *args, True, postal, place, packed, mode="shipping", price=price, quantity=quantity, keep=True
                )
                if attempt.get("error"):
                    return attempt
                result = read()
                if not result.get("price_match") or not result.get("quantity_match"):
                    return {**result, "error": "Check saved price and quantity."}
    except Exception:
        return {"error": "Could not verify the draft. Check the running signed-in eBay profile and both fields."}
    if result.get("shipping_match") and result.get("return_match") and not result.get("error"):
        result.update(shipping_policy=shipping, return_policy=returns, policies_verified=True)
        if postal and not result.get("ship_from_verified"):
            return {**result, "error": "Policies verified. Check ship-from ZIP and city in the existing draft."}
        if packed:
            if not result.get("package_verified"):
                return {**result, "error": "Policies verified. Check package measurements in the existing draft."}
            result.update(packed_oz=packed[0] * 16 + packed[1], package_inches=packed[2:])
        return result
    return {"error": "Both saved policy selections could not be confirmed in the reopened draft.", **result}
