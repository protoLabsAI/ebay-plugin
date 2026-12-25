"""Fill blank business policies only on an identified, unpublished Seller Hub draft."""

import json
import re

from . import background

_EDITOR = r"""(async () => {
    const [id, sku, title, shipping, returns, apply, postal, place, packed] = INPUT;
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
    if (!valid()) return {error:"Could not confirm the unpublished draft in the editor."};
    const preferences = one(document,'button[aria-label="Your settings - edit"]');
    if (!preferences) return {error:"Cannot locate draft preferences."};
    preferences.click();
    if (!await wait(() => input('returnsPolicyId'))) return {error:"Missing return policy control."};
    const dialog = input('returnsPolicyId').closest('[role=dialog]');
    const done = dialog && [...dialog.querySelectorAll('button')].filter(b=>norm(b.innerText)==='Done');
    if (done?.length !== 1) return {error:"Cannot confirm the return policy dialog."};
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
    const same = (name,i) => input(name)?.value !== '' && Number(input(name)?.value) === packed[i];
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
    const before = report(ship(),ret());
    if (!apply || (before.shipping_match && before.return_match && (!postal || originMatches()) && (!packed || packOK()))) return before;
    if (conflict()) return {error:"Existing package fields differ. Review them before changing measurements.",...before};
    if (postal && !originMatches() && (!us() || !zip() || zip().disabled || (zip().value && zip().value !== postal) || city()))
        return {error:"Check the existing item location. Only a blank US location can be filled.",...before};
    if (before.conflict || !before.shipping_available || !before.return_available)
        return {error:"Both exact named policies must be available. Check existing selections before changing them.",...before};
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
    if (!await wait(closed) || !await choose(ship))
        return {error:"Could not select the shipping policy. Check both fields."};
    if (packed) {
        for (const [i,name] of fields.entries()) {
            if (!same(name,i) && !await fill(input(name),packed[i]))
                return {error:"Check existing package measurements."};
        }
        if (!packOK()) return {error:"Could not confirm package measurements."};
    }
    await pause(500);
    const save = one(document,'button[aria-label="Save for later"]');
    if (!valid() || (packed && !packOK()) || !ship().selected || !closed() || (ret().control && !ret().selected) ||
        save?.type !== 'button' || norm(save.innerText) !== 'Save for later' || save.disabled)
        return {error:"Unable to confirm draft-only Save for later."};
    save.click();
    return {attempted:true};
})()"""


def configured(cfg):
    return all(isinstance(cfg.get(k), str) and cfg[k].strip() for k in ("draft_shipping_policy", "draft_return_policy"))


def check(profile, draft_id, sku, title, shipping, returns, apply, postal="", place="", packed=None):
    if not re.fullmatch(r"[0-9]{5,22}", str(draft_id)):
        raise ValueError("Expected a numeric Seller Hub draft ID.")
    url = f"https://www.ebay.com/sl/list?mode=AddItem&draft_id={draft_id}"
    args = json.dumps([str(draft_id), sku, title, shipping, returns, apply, postal, place, packed])
    return background._connect(profile, url, _EDITOR.replace("INPUT", args), 4, draft_edit=apply)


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


def reconcile(cfg, sku, title, apply, packed=None):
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
        if apply:
            attempt = check(*args, True, postal, place, packed)
            if attempt.get("error"):
                return attempt
        # Independent navigation, including after an idempotent fill.
        result = check(*args, False, postal, place, packed)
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
