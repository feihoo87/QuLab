"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("qulab");
if (token) sessionStorage.setItem("qulab", token);
history.replaceState(null, "", "/");
const actions = {create:"初始化", fork:"分支", commit:"修改", publish:"校准发布", merge:"合并", rollback:"回滚"};
const pending = new Map(), entries = new Map(), groups = new Map(), expanded = new Set();
let head, group = "", selected, log = false, target, submission, loading = false;
const esc = k => k.replaceAll("\\","\\\\").replaceAll(".","\\.");
const under = (key, p) => !p || key === p || key.startsWith(p + ".");
const fmt = v => v === undefined ? "（不存在）" : JSON.stringify(v);
const short = v => typeof v === "string" ? v : fmt(v);
const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined) e.textContent = text;
    if (cls) e.className = cls;
    return e;
};
function notice(e) {
    $("notice").textContent = e ? e.message || String(e) : "";
    $("notice").hidden = !e;
}
function button(text, cls, action) {
    const b = el("button", text, cls);
    b.type = "button";
    b.onclick = () => Promise.resolve().then(action).catch(notice);
    return b;
}
async function api(op, args={}) {
    const r = await fetch("/api/" + op, {method:"POST", body:JSON.stringify(args),
        headers:{"Content-Type":"application/json", Authorization:"Bearer " + token}});
    if (r.status === 403) throw Error("请使用终端中显示的完整链接重新打开。");
    if (!r.headers.get("content-type")?.includes("application/json"))
        throw Error("配置服务无法响应。请检查终端日志。");
    const data = await r.json();
    if (r.status === 409) throw Error("当前版本已是 v" + data.current +
        "，本次没有写入。请核对最新值。" + (data.paths.length ? " 冲突路径 " + data.paths.join("、") : ""));
    if (!r.ok) throw Error(data.error || r.statusText);
    return data;
}
let rules;
function indexRules(input) {
    const root = new Map();
    for (const [pattern, rule] of Object.entries(input)) {
        let node = root;
        for (const key of pattern.match(/(?:\\.|[^.\\])+/g)) {
            if (!node.has(key)) node.set(key, new Map());
            node = node.get(key);
        }
        node.rule = rule;
    }
    return root;
}
function lookup(keys) {
    let nodes = [rules], locked = false;
    for (const key of keys) {
        nodes = nodes.flatMap(n => [n.get("*"),n.get(esc(key))]).filter(Boolean);
        locked ||= nodes.some(n => n.rule?.readonly);
    }
    return Object.assign({}, ...nodes.map(n => n.rule), {readonly:locked});
}
function classify(value, keys=[], spec=head.template, locked=false) {
    const path = keys.map(esc).join(".");
    const policy = lookup(keys);
    locked ||= !!spec?.readonly || policy.readonly;
    if (!path || (value && typeof value === "object" && !Array.isArray(value) && (spec || Object.keys(value).length))) {
        const item = {path, keys, value, spec, locked, children:[], count:0};
        groups.set(path,item);
        const fields = Object.entries(value);
        if (spec?.kind === "map") fields.sort(([a],[b]) => a.localeCompare(b,undefined,{numeric:true}));
        for (const [k,v] of fields) {
            const field = spec?.kind === "map" ? spec.item : spec?.children[k];
            const node = field?.kind === "select" ? field.cases[value[field.by]] : field;
            const child = classify(v,[...keys,k],node,locked || !!field?.readonly);
            if (child) item.children.push(child);
            item.count += child ? child.count : 1;
        }
        return item;
    }
    const rule = {...spec,...policy,readonly:locked};
    if (spec) {
        const parent = groups.get(keys.slice(0,-1).map(esc).join("."));
        rule.required = policy.required || (parent?.spec?.kind!=="map" && spec.required !== false);
    }
    entries.set(path,{path, keys, value, rule});
}
function jump(path) {
    const item = entries.get(path) || groups.get(path);
    if (!item) throw Error("引用目标尚未提交");
    const keys = item.keys.slice(0,entries.has(path) ? -1 : undefined);
    group = keys.map(esc).join(".");
    for (let n=1; n<=keys.length; n++) expanded.add(keys.slice(0,n).map(esc).join("."));
    $("search").value = "";
    log = false; selected = entries.has(path) ? path : null;
    navigation(); list(true);
    $("tree").querySelector(".active")?.scrollIntoView({block:"nearest"});
}
const scale = (rule,v) => typeof v === "number" && rule.display_scale ?
    Number((v * rule.display_scale).toPrecision(15)) : v;
function navigation() {
    function render(item, parent) {
        const p = item.path;
        const row = button("", "nav" + (p === group && !log ? " active" : ""), () => {
            if (expanded.has(p)) expanded.delete(p); else expanded.add(p);
            group = p; log = false; $("search").value = "";
            navigation(); list(true);
        });
        const k = item.keys.at(-1);
        row.append(el("span", p && item.children.length ? (expanded.has(p) ? "▾" : "▸") : "·"),
            el("b", !p ? "全部参数" : (item.spec?.title ? item.spec.title+"  "+k : k)),
            el("em",item.count));
        row.title = p;
        parent.append(row);
        if (p && !expanded.has(p)) return;
        const nest = p ? el("div",undefined,"branch") : parent;
        for (const child of item.children) render(child,nest);
        if (p) parent.append(nest);
    }
    $("tree").replaceChildren();
    render(groups.get(""),$("tree"));
}
function status() {
    $("status").textContent = head.read_only ? "只读" : pending.size ? pending.size+" 项待提交" : "已载入";
    $("review").disabled = !pending.size;
}
function missingFields(node) {
    return Object.entries(node.spec?.children || {}).filter(([key,f]) => {
        const rule = lookup([...node.keys,key]);
        return !Object.hasOwn(node.value,key) && f.required===false &&
            !f.readonly && !rule.readonly && !rule.fixed_paths;
    });
}
function list(reset=false) {
    status();
    const box = $("list"), term = $("search").value.trim().toLowerCase();
    const rows = [...entries.values()].filter(i => term ?
        (i.path+" "+(i.rule.title || "")+" "+(i.rule.description || "")+" "+short(i.value)).toLowerCase().includes(term) : under(i.path,group));
    $("params").className = log ? "" : "current";
    $("log").className = log ? "current" : "";
    $("breadcrumb").textContent = head.name + (group && !term && !log ? "  /  "+group : "  /  v"+head.revision);
    $("section").textContent = log ? "版本历史" : term ? "搜索结果" : group ? groups.get(group).keys.at(-1) : "全部参数";
    $("count").textContent = log ? "" : rows.length + " 项";
    const node = groups.get(group);
    $("add").hidden = log || head.read_only || node.locked ||
        !!head.template && (node.spec.kind==="map" ? lookup([...node.keys,"*"]).fixed_paths : !missingFields(node).length);
    $("add").textContent = node.spec?.kind==="map" ? "＋ 新增实例" : "＋ 新增参数";
    box.replaceChildren();
    if (reset) box.parentElement.scrollTop = 0;
    if (log) {
        $("detail").replaceChildren(el("p","选择历史版本，检查与当前版本的差异。"));
        $("label").textContent = "版本对比";
        $("back").hidden = true;
        events(box).catch(notice);
        return;
    }
    if (reset && !rows.some(i => i.path === selected)) selected = rows[0]?.path;
    const titles = el("div",undefined,"entry heading");
    titles.append(el("span","参数 / 路径"), el("span","当前值"), el("span","单位","unit"));
    box.append(titles);
    let offset = 0;
    function more() {
        for (const i of rows.slice(offset, offset+150)) {
            const changed = pending.has(i.path);
            const row = button("", "entry"+(changed ? " pending" : ""), () => {
                selected = i.path;
                box.querySelector(".selected")?.classList.remove("selected");
                row.classList.add("selected");
                detail(i);
            });
            if (selected === i.path) row.classList.add("selected");
            const title = el("span");
            title.append(el("b",i.rule.title || i.keys.at(-1)),el("small",i.path));
            row.title = i.path;
            row.append(title,el("span",short(scale(i.rule,changed ? pending.get(i.path).after : i.value)),"val"),
                el("span",i.rule.display_unit || i.rule.unit || "—","unit"));
            box.append(row);
        }
        offset += 150;
        if (rows.length > offset) {
            const next = button("显示更多","link",() => { next.remove(); more(); });
            box.append(next);
        }
    }
    more();
    if (!rows.length) box.append(el("p","没有匹配的参数"));
    if (reset) {
        detail(entries.get(selected));
        box.querySelector(".selected")?.scrollIntoView({block:"nearest"});
    }
}
function changeBox(c) {
    const box = el("div",undefined,"edits");
    box.append(el("b",c.path,"mono"),el("code","− "+fmt(c.before),"old"),el("code","+ "+fmt(c.after),"new"));
    return box;
}
async function events(parent, path, before=head.revision+1) {
    const batch = el("div");
    parent.append(batch);
    const {items,next_before} = await api("history",{path,before,limit:path ? 10 : 40});
    for (const v of items) {
        const row = button("", "event", () => preview(v,path));
        row.append(el("b","v"+v.revision+" · "+actions[v.action]+" · "+v.author),
            el("small",new Date(v.created).toLocaleString()),el("div",v.reason));
        if (v.source_run) row.append(el("small","Run "+v.source_run));
        if (path) row.append(el("span",fmt(v.changes[0].before)+" → "+fmt(v.changes[0].after),"mono"));
        else row.append(el("small",v.changes.map(i => i.path).join("  ·  ")));
        batch.append(row);
    }
    if (next_before) {
        const more = button("更早版本","link",() => { more.remove(); return events(parent,path,next_before); });
        batch.append(more);
    }
}
async function preview(v,path) {
    const pane = el("div");
    $("detail").replaceChildren(pane);
    $("label").textContent = "v"+head.revision+" → v"+v.revision;
    $("back").hidden = !path;
    const {changes} = await api("diff",{start:head.revision,end:v.revision,path});
    if (!changes.length) pane.append(el("p","与当前版本一致"));
    if (changes.length && !head.read_only)
        pane.append(button("回滚"+(path ? "此参数" : "整棵树")+"到 v"+v.revision,"danger",
            () => review({revision:v.revision,path,changes})));
    for (const c of changes) pane.append(changeBox(c));
}
function safe(v) {
    if (v && typeof v === "object") return Object.values(v).every(safe);
    return typeof v !== "number" || (Number.isFinite(v) && (!Number.isInteger(v) || Number.isSafeInteger(v)));
}
function inputFor(rule,current,locked,typed=true) {
    const kind = rule.type;
    let editor, read;
    if (typed && kind==="boolean" && !rule.nullable && current!==undefined && !rule.choices) {
        editor = el("input"); editor.type = "checkbox"; editor.checked = current;
        read = () => editor.checked;
    } else if (typed && kind==="array" && Array.isArray(current) &&
            current.flat(Infinity).length <= 128 && current.length <= 128 && (rule.shape?.length || 1)<=2) {
        editor = el("div",undefined,"matrix");
        const rows = [], matrix = rule.shape?.length===2;
        function appendRow(row) {
            const tr = el("div",undefined,"row");
            const fields = row.map(value => inputFor({type:rule.items},value,locked));
            for (const f of fields) tr.append(f.editor);
            const entry = {tr,fields};
            rows.push(entry);
            if (!locked && !rule.shape?.length)
                tr.append(button("移除","link",() => {rows.splice(rows.indexOf(entry),1);tr.remove();}));
            editor.append(tr);
        }
        for (const row of current) appendRow(matrix ? row : [row]);
        if (!locked && !rule.shape?.length)
            editor.append(button("＋ 新增元素","link",() => appendRow([undefined])));
        read = () => rows.map(({fields}) => matrix ? fields.map(f=>f.read()) : fields[0].read());
    } else if (typed && (kind==="ref" || kind==="boolean" || rule.choices)) {
        editor = el("select");
        const options = kind==="ref" ? [...groups.values()].filter(g =>
            g.spec?.name === rule.target && Object.entries(rule.match || {}).every(([k,v]) => g.value[k] === v)
        ).map(g => g.path) : [...(rule.choices || [true,false])];
        if (rule.nullable && !options.includes(null)) options.unshift(null);
        for (const v of options) editor.add(new Option(short(scale(rule,v)),fmt(v)));
        if (current!==undefined) editor.value = fmt(current);
        else editor.insertBefore(new Option("请选择","",true,true),editor.firstChild);
        read = () => { if (!editor.value) throw Error("请先选择一个值"); return JSON.parse(editor.value); };
    } else if (typed && ["number","integer"].includes(kind)) {
        editor = el("input");
        editor.type = "number";
        editor.step = kind === "integer" ? rule.display_scale || 1 : "any";
        if (rule.min!==undefined) editor.min = scale(rule,rule.min);
        if (rule.max!==undefined) editor.max = scale(rule,rule.max);
        editor.value = scale(rule,current) ?? "";
        const initial = editor.value;
        read = () => {
            if (!editor.value && rule.nullable && !editor.validity.badInput) return null;
            if (!editor.value || !editor.reportValidity()) throw Error("请填写有效数值");
            if (editor.value===initial) return current;
            return editor.valueAsNumber/(rule.display_scale || 1);
        };
    } else {
        const raw = kind==="string" && !rule.nullable;
        editor = el(typed && raw ? "input" : "textarea");
        editor.value = raw ? current ?? "" : JSON.stringify(current,null,2) ?? "";
        editor.rows = Math.max(2,Math.min(9,editor.value.split("\n").length));
        editor.spellcheck = false;
        read = () => raw ? editor.value : JSON.parse(editor.value);
    }
    editor.disabled = locked;
    if (kind==="ref" && !locked && editor.options.length>8) {
        const search = el("input"), options = [...editor.options];
        search.type = "search"; search.placeholder = "筛选引用目标";
        search.oninput = () => {
            const term = search.value.toLowerCase(), selected = editor.value;
            const filtered = options.filter(o=>o.text.toLowerCase().includes(term));
            editor.replaceChildren(...filtered);
            editor.value = selected;
        };
        return {editor,read,locked,search};
    }
    return {editor,read,locked};
}
function newInstance() {
    const node = groups.get(group), pane = $("detail");
    if (node.locked) return;
    const map = node.spec.kind==="map";
    $("label").textContent = "新增实例";
    $("back").hidden = false;
    const key = el(map ? "input" : "select"), body = el("div");
    pane.replaceChildren(el("code",group),el("label",map ? "实例名称" : "可选参数"),key,body);
    function build(parent,spec,name) {
        if (spec.kind === "field") {
            const field = inputFor(spec,spec.default,false);
            const label = el("label",[spec.title || name,spec.display_unit || spec.unit].filter(Boolean).join(" · "));
            if (field.search) label.append(field.search);
            label.append(field.editor); parent.append(label);
            return field;
        }
        const box = el("fieldset");
        box.append(el("legend",spec.title || name));
        parent.append(box);
        if (spec.kind==="map") {
            const inputs = [];
            const add = () => {
                const id = el("input"); id.placeholder = "实例名称"; box.append(id);
                inputs.push([id,build(box,spec.item,spec.item.name || name)]);
            };
            for (let n=0;n<(spec.min_items||0);n++) add();
            box.append(button("＋ 添加","link",add));
            return {read:() => {
                const pairs=inputs.map(([id,f]) => [id.value.trim(),f.read()]);
                if (pairs.some(([k])=>!k) || new Set(pairs.map(([k])=>k)).size!==pairs.length) throw Error("名称为空或重复");
                return Object.fromEntries(pairs);
            }};
        }
        const fields = new Map(), selectors = [];
        for (const [k,f] of Object.entries(spec.children)) {
            if (f.required===false && !Object.hasOwn(f,"default")) continue;
            if (f.kind==="select") selectors.push([k,f]);
            else fields.set(k,build(box,f,k));
        }
        for (const [k,f] of selectors) {
            const slot = el("div"), by = fields.get(f.by);
            box.append(slot);
            function select() {
                slot.replaceChildren(); fields.delete(k);
                if (!by.editor.value) return;
                const tag = by.read();
                if (Object.hasOwn(f.cases,tag)) fields.set(k,build(slot,f.cases[tag],k));
            }
            by.editor.addEventListener("change",select); select();
        }
        return {read:()=>Object.fromEntries([...fields].map(([k,v])=>[k,v.read()]))};
    }
    let field;
    if (map) field = build(body,node.spec.item,node.spec.item.name || "值");
    else {
        for (const [k,f] of missingFields(node)) key.add(new Option(f.title || k,k));
        key.onchange = () => {
            body.replaceChildren();
            const spec = node.spec.children[key.value];
            field = build(body,spec.kind==="select"?spec.cases[node.value[spec.by]]:spec,key.value);
        };
        key.onchange();
    }
    pane.append(button("暂存新增","primary",() => {
        const k = key.value.trim(), path = [...node.keys,k].map(esc).join(".");
        if (!k || Object.hasOwn(node.value,k) || pending.has(path)) throw Error("名称为空或重复");
        const after = field.read();
        if (!safe(after)) throw Error("数值超出浏览器精确范围");
        pending.set(path,{path,after}); notice(); list(true);
    }));
    key.focus();
}
function detail(item, add=false) {
    const pane = $("detail");
    $("label").textContent = add ? "新增参数" : "参数详情";
    $("back").hidden = !add;
    pane.replaceChildren();
    if (!item && !add) return;
    const {path,rule={},value} = item || {};
    const key = el("input");
    if (add) {
        key.placeholder = "输入完整路径";
        key.value = group ? group+"." : "";
        pane.append(el("label","完整路径"),key);
        key.focus();
    } else {
        pane.append(el("code",path),el("p",rule.description || ""));
    }
    const kind = add ? "JSON" : rule.type || (value === null ? "null" : Array.isArray(value) ? "array" : typeof value);
    const current = pending.get(path)?.after === undefined ? value : pending.get(path).after;
    const field = inputFor(rule,current,head.read_only || !!rule.readonly || !safe(value),!add && !!head.template);
    const label = el(field.editor.tagName==="DIV"?"div":"label",[rule.title || kind,rule.display_unit || rule.unit,field.locked ? "只读" : ""].filter(Boolean).join(" · "));
    if (field.search) pane.append(field.search);
    label.append(field.editor);
    pane.append(label);
    const bounds = [["min","≥"],["gt",">"],["max","≤"],["lt","<"]].filter(([k]) => k in rule);
    if (bounds.length) pane.append(el("p",bounds.map(([k,op]) => op+" "+scale(rule,rule[k])).join("  ·  ")));
    if (!safe(value)) pane.append(el("p","数值超出浏览器精确整数范围，请使用 Python 读取及编辑。"));
    if (kind === "ref") pane.append(button("查看引用目标 ↗","link",() => jump(field.read())));
    if (!field.locked) {
        function stage(remove) {
            const k = add ? key.value.trim() : path;
            if (!k || (add && (entries.has(k) || groups.has(k) || pending.has(k))))
                throw Error("路径为空或已存在");
            if (add && lookup(k.match(/(?:\\.|[^.\\])+/g)?.map(v => v.replace(/\\(.)/g,"$1")) || []).readonly)
                throw Error("该路径为只读");
            const after = remove ? undefined : field.read();
            if (!safe(after)) throw Error("数值超出浏览器精确范围");
            if (fmt(after) === fmt(value)) pending.delete(k);
            else pending.set(k,{path:k,before:value,after});
            notice(); list(); detail(entries.get(selected));
        }
        const controls = el("div",undefined,"toolbar");
        controls.append(button("暂存修改","primary",() => stage(false)));
        if (!add && !rule.required && !rule.fixed_paths) controls.append(button("删除","link danger",() => stage(true)));
        pane.append(controls);
    }
    if (!add) {
        if (pending.has(path)) pane.append(changeBox(pending.get(path)));
        const incoming = Object.entries(head.references || {}).filter(([,v]) => under(path,v));
        if (incoming.length) {
            pane.append(el("hr"),el("strong","引用此对象的参数"));
            for (const [p] of incoming) pane.append(button(p,"link reference",() => jump(p)));
        }
        pane.append(el("hr"),el("strong","参数历史"),el("p","选择记录可查看回滚差异"));
        events(pane,path).catch(notice);
    }
}
const form = $("approval"), dialog = $("dialog");
function review(restore) {
    if (restore && pending.size) throw Error("请先提交或撤销暂存的修改，再回滚。");
    target = restore;
    $("caption").textContent = restore ? "回滚到 v"+restore.revision : "检查更改";
    $("base").textContent = head.name+"  /  基于 v"+head.revision+" 提交，保留全部历史。";
    $("changes").replaceChildren();
    $("error").textContent = "";
    $("rebase").hidden = form.elements.source_run.parentElement.hidden = !!restore;
    form.elements.rebase.checked = false;
    for (const c of restore ? restore.changes : pending.values()) {
        const row = changeBox(c);
        if (!restore) row.append(button("撤销","link",() => {
            row.remove(); pending.delete(c.path); list(true);
            if (!pending.size) dialog.close();
        }));
        $("changes").append(row);
    }
    if (!dialog.open) dialog.showModal();
}
form.onsubmit = async event => {
    event.preventDefault();
    if (loading) return;
    const args = {author:form.elements.author.value,reason:form.elements.reason.value,expected_revision:head.revision};
    if (target) Object.assign(args,{revision:target.revision,path:target.path});
    else {
        const changes = [...pending.values()];
        args.patch = Object.fromEntries(changes.filter(c => c.after !== undefined).map(c => [c.path,c.after]));
        args.delete = changes.filter(c => c.after === undefined).map(c => c.path);
        args.rebase = form.elements.rebase.checked;
        if (form.elements.source_run.value) args.source_run = form.elements.source_run.value;
    }
    const payload = JSON.stringify(args);
    if (submission?.payload !== payload) submission = {payload,key:crypto.randomUUID()};
    loading = $("confirm").disabled = $("cancel").disabled = true;
    try {
        await api(target ? "rollback" : "commit",{...args,request_key:submission.key});
        form.elements.reason.value = form.elements.source_run.value = "";
        pending.clear();
        dialog.close();
        await refresh();
    } catch (err) {
        if (dialog.open) $("error").textContent = err.message;
        else notice(err);
    } finally {
        loading = $("confirm").disabled = $("cancel").disabled = false;
    }
};
async function refresh() {
    if (pending.size && !confirm("刷新会丢弃暂存的修改，继续吗？")) return;
    head = await api("get");
    pending.clear(); entries.clear(); groups.clear(); notice();
    rules = indexRules(head.rules);
    classify(head.value);
    if (!groups.has(group)) group = "";
    $("title").textContent = head.name;
    $("rev").textContent = "v"+head.revision;
    $("rev").title = head.digest;
    $("review").hidden = head.read_only;
    $("add").hidden = head.read_only || !!head.rules["*"]?.readonly;
    navigation(); list(true);
}
$("refresh").onclick = () => refresh().catch(notice);
$("review").onclick = () => review();
$("cancel").onclick = () => dialog.close();
dialog.oncancel = e => { if (loading) e.preventDefault(); };
$("add").onclick = () => head.template ? newInstance() : detail(null,true);
$("back").onclick = () => detail(entries.get(selected));
$("log").onclick = () => {log = true; navigation(); list(true);};
$("params").onclick = $("search").oninput = () => {log = false; navigation(); list(true);};
window.onkeydown = e => {
    if (!dialog.open && e.key === "/" && !["INPUT","TEXTAREA","SELECT"].includes(e.target.tagName)) {
        e.preventDefault(); $("search").focus();
    }
};
window.onbeforeunload = e => {
    if (pending.size) {e.preventDefault(); e.returnValue = true;}
};
refresh().catch(notice);
