"""Look and feel: CSS, inline SVG icons, and small HTML components.

Design notes
* Pure CSS animation, no JavaScript, no external fonts/images/services (works offline, nothing leaks).
* Every animation is switched off under `prefers-reduced-motion`.
* Cards use translucent neutrals so they read correctly on light and dark Streamlit themes.
* Anything that came from a user or the database goes through esc() before it is placed in markup.
"""
from __future__ import annotations

import html
from typing import Optional

import streamlit as st

from denial_agent import config

TEAL, TEAL_LIGHT, NAVY, BLUE = "#0F766E", "#14B8A6", "#0B2B40", "#2563EB"

# 24x24 line icons (stroke = currentColor). Drawn for this app; no third-party artwork.
_ICONS = {
    "upload": '<path d="M12 16V4"/><path d="M7 9l5-5 5 5"/><path d="M5 20h14"/>',
    "quality": '<path d="M12 3l8 3v5c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6z"/><path d="M8.5 12l2.5 2.5 5-5"/>',
    "classify": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/>'
                '<rect x="3" y="14" width="7" height="7" rx="1.5"/><path d="M14 17.5h7M17.5 14v7"/>',
    "admin": '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
    "hospital": '<path d="M3 21h18"/><path d="M5 21V7l7-4 7 4v14"/><path d="M12 9v6M9 12h6"/>',
    "stethoscope": '<path d="M5 3h2M13 3h2"/><path d="M6 3v5a4 4 0 0 0 8 0V3"/><path d="M10 12v3a5 5 0 0 0 10 0v-1"/>'
                   '<circle cx="20" cy="12" r="2"/>',
    "heartpulse": '<path d="M12 20s-7-4.4-8.6-9A4.7 4.7 0 0 1 12 7.5 4.7 4.7 0 0 1 20.6 11C19 15.6 12 20 12 20z"/>'
                  '<path d="M6 12h3l1.5-3 3 6L15 12h3"/>',
    "document": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 14l2 2 4-4"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M16 16l5 5"/>',
    "lock": '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "rootcause": '<circle cx="12" cy="5" r="2.2"/><circle cx="5.5" cy="19" r="2.2"/><circle cx="18.5" cy="19" r="2.2"/>'
                 '<path d="M12 7.2v4.3M12 11.5l-5.2 5.4M12 11.5l5.2 5.4"/>',
    "worklist": '<path d="M4 6h2M4 12h2M4 18h2M10 6h10M10 12h10M10 18h10"/><path d="M3.5 6.2l.8.8 1.4-1.6"/>',
    "analytics": '<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
    "summary": '<path d="M6 3h9l4 4v14H6z"/><path d="M14 3v5h5M9 12h7M9 16h7"/>',
    "review": '<path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z"/><path d="M8.5 12l2.5 2.5L15.5 10"/>',
    "people": '<circle cx="9" cy="8" r="3.2"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><path d="M16 5.2a3.2 3.2 0 0 1 0 5.6M18 14.4c1.8.8 3 2.5 3 4.6"/>',
}

NAV_ICONS = {  # Streamlit's built-in Material Symbols for sidebar navigation
    "upload": ":material/upload_file:", "quality": ":material/fact_check:",
    "classify": ":material/category:", "admin": ":material/admin_panel_settings:",
    "rootcause": ":material/troubleshoot:", "worklist": ":material/checklist:",
    "analytics": ":material/bar_chart:", "summary": ":material/summarize:",
    "review": ":material/verified:",
}

_ECG_PATH = "M0 30 H46 L54 30 L60 12 L70 52 L80 22 L86 30 H150 L158 30 L164 8 L174 56 L184 20 L190 30 H260"


def icon(name: str, size: int = 22) -> str:
    return ('<svg class="di-ico" viewBox="0 0 24 24" width="{s}" height="{s}" fill="none" stroke="currentColor" '
            'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{p}</svg>'
            ).format(s=size, p=_ICONS[name])


def ecg_svg(css_class: str = "di-ecg") -> str:
    return ('<svg class="{c}" viewBox="0 0 260 64" preserveAspectRatio="none" fill="none" stroke="currentColor" '
            'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="{d}"/></svg>').format(c=css_class, d=_ECG_PATH)


def logo_mark_svg(size: int = 40) -> str:
    """The app's mark: a shield with a medical cross, on a teal gradient tile."""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40" width="{s}" height="{s}" role="img" aria-label="{n}">'
        '<defs><linearGradient id="dim" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{a}"/>'
        '<stop offset="1" stop-color="{b}"/></linearGradient></defs>'
        '<rect width="40" height="40" rx="10" fill="url(#dim)"/>'
        '<path d="M20 7l11 4v8c0 7.2-4.7 11.6-11 14-6.3-2.4-11-6.8-11-14v-8z" fill="none" stroke="#fff" stroke-width="2" '
        'stroke-linejoin="round" opacity=".95"/>'
        '<path d="M20 14v12M14 20h12" stroke="#fff" stroke-width="2.6" stroke-linecap="round"/></svg>'
    ).format(s=size, a=TEAL, b=TEAL_LIGHT, n=esc(config.APP_NAME))


def logo_lockup_svg(provider: str) -> str:
    """Wide logo for the sidebar: mark + app name + provider name (escaped, shortened)."""
    shown = provider if len(provider) <= 26 else provider[:25].rstrip() + "…"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 46" width="200" height="46" role="img" aria-label="{n}">'
        '<defs><linearGradient id="dil" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{a}"/>'
        '<stop offset="1" stop-color="{b}"/></linearGradient></defs>'
        '<rect x="0" y="3" width="40" height="40" rx="10" fill="url(#dil)"/>'
        '<path d="M20 10l11 4v8c0 7.2-4.7 11.6-11 14-6.3-2.4-11-6.8-11-14v-8z" fill="none" stroke="#fff" stroke-width="2" '
        'stroke-linejoin="round"/><path d="M20 17v12M14 23h12" stroke="#fff" stroke-width="2.6" stroke-linecap="round"/>'
        '<text x="50" y="21" font-family="Segoe UI, Roboto, Helvetica, Arial, sans-serif" font-size="15" font-weight="700" '
        'fill="{navy}">{n}</text>'
        '<text x="50" y="38" font-family="Segoe UI, Roboto, Helvetica, Arial, sans-serif" font-size="11.5" font-weight="600" '
        'fill="{a}">{p}</text></svg>'
    ).format(n=esc(config.APP_NAME), p=esc(shown), a=TEAL, b=TEAL_LIGHT, navy=NAVY)


CSS = """
<style>
:root{
  --di-teal:#0F766E; --di-teal2:#14B8A6; --di-navy:#0B2B40; --di-blue:#2563EB; --di-amber:#D97706; --di-violet:#7C3AED;
  --di-card:rgba(127,127,127,.07); --di-line:rgba(127,127,127,.24);
}
@keyframes diFadeUp{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes diGradient{0%{background-position:0% 50%}50%{background-position:100% 50%}100%{background-position:0% 50%}}
@keyframes diEcg{0%{stroke-dashoffset:520}60%{stroke-dashoffset:0}100%{stroke-dashoffset:-520}}
@keyframes diFloat{0%,100%{transform:translateY(0)}50%{transform:translateY(-6px)}}
@keyframes diPulse{0%,100%{box-shadow:0 0 0 0 rgba(20,184,166,.0)}50%{box-shadow:0 0 0 6px rgba(20,184,166,.14)}}
@keyframes diShine{0%{transform:translateX(-120%)}100%{transform:translateX(220%)}}

/* ---- page canvas ---- */
.stApp{background-image:radial-gradient(1100px 480px at 88% -8%,rgba(20,184,166,.12),transparent 62%),
                        radial-gradient(900px 420px at -8% 6%,rgba(37,99,235,.08),transparent 58%);}
[data-testid="stMainBlockContainer"]{animation:diFadeUp .45s ease both;padding-top:2.2rem}
[data-testid="stHeader"]{background:transparent}
h2,h3{letter-spacing:-.01em}
[data-testid="stElementContainer"]:has(> style),[data-testid="stElementContainer"]:has(> [data-testid="stHtml"] style){display:none}

/* ---- banner ---- */
.di-banner{position:relative;overflow:hidden;border-radius:20px;padding:22px 26px;margin:0 0 20px;color:#fff;display:flex;gap:18px;
  align-items:center;background:linear-gradient(120deg,#0B2B40 0%,#0F766E 55%,#14B8A6 100%);background-size:220% 220%;
  animation:diGradient 14s ease infinite,diFadeUp .55s ease both;box-shadow:0 14px 34px -16px rgba(15,118,110,.7)}
.di-banner::after{content:"";position:absolute;top:0;bottom:0;width:40%;left:0;background:linear-gradient(100deg,transparent,rgba(255,255,255,.14),transparent);
  transform:translateX(-120%);animation:diShine 7s ease-in-out infinite;pointer-events:none}
.di-banner .di-badge{flex:0 0 auto;width:54px;height:54px;border-radius:16px;display:grid;place-items:center;background:rgba(255,255,255,.16);
  border:1px solid rgba(255,255,255,.28);animation:diFloat 5s ease-in-out infinite;color:#fff !important}
.di-banner .di-text{position:relative;z-index:1;min-width:0;flex:1 1 auto;padding-right:30%}
.di-banner .di-title{font-size:1.7rem;font-weight:750;line-height:1.15;color:#fff !important;margin:0}
.di-banner .di-sub{margin:.3rem 0 0;font-size:.98rem;color:rgba(255,255,255,.88) !important}
.di-banner .di-ecg{position:absolute;right:2%;bottom:10px;width:27%;height:58px;color:#fff;opacity:.4;pointer-events:none}
@media (max-width:900px){.di-banner .di-text{padding-right:0}.di-banner .di-ecg{display:none}}
.di-ecg path,.di-hero .di-ecg path{stroke-dasharray:260;stroke-dashoffset:520;animation:diEcg 3.6s linear infinite}

/* ---- sidebar ---- */
[data-testid="stSidebar"]{border-right:1px solid var(--di-line)}
[data-testid="stSidebarHeader"]{padding-top:1rem;padding-bottom:.4rem}
[data-testid="stSidebarLogo"]{height:auto !important;width:100% !important;max-width:200px;object-fit:contain}
[data-testid="stSidebarNavLink"]{border-radius:10px;transition:transform .16s ease,background-color .16s ease}
[data-testid="stSidebarNavLink"]:hover{transform:translateX(3px);background:rgba(15,118,110,.10)}
[data-testid="stSidebarNavLink"][aria-current="page"]{background:linear-gradient(90deg,rgba(15,118,110,.20),rgba(15,118,110,.05));
  box-shadow:inset 3px 0 0 var(--di-teal);font-weight:650}
.di-user{display:flex;gap:11px;align-items:center;padding:11px 12px;border-radius:14px;background:var(--di-card);border:1px solid var(--di-line);margin:4px 0 10px}
.di-avatar{width:38px;height:38px;border-radius:50%;display:grid;place-items:center;font-weight:700;font-size:.9rem;color:#fff;flex:0 0 auto;
  background:linear-gradient(135deg,var(--di-teal),var(--di-teal2));animation:diPulse 4s ease-in-out infinite}
.di-user .di-name{font-weight:650;line-height:1.2;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.di-pill{display:inline-block;font-size:.68rem;font-weight:700;letter-spacing:.04em;text-transform:uppercase;padding:2px 8px;border-radius:999px;color:#fff;margin-top:3px}
.di-pill.admin{background:var(--di-violet)} .di-pill.analyst{background:var(--di-teal)} .di-pill.reviewer{background:var(--di-blue)}
.di-safe{display:flex;gap:9px;align-items:flex-start;font-size:.82rem;padding:10px 12px;border-radius:12px;color:#92400E;background:rgba(217,119,6,.12);
  border:1px solid rgba(217,119,6,.35)}
.di-safe svg{flex:0 0 auto;margin-top:1px}

/* ---- KPI cards (st.metric) ---- */
[data-testid="stMetric"]{background:var(--di-card);border:1px solid var(--di-line);border-left:4px solid var(--di-teal);border-radius:14px;
  padding:14px 16px;transition:transform .18s ease,box-shadow .18s ease;animation:diFadeUp .5s ease both}
[data-testid="stMetric"]:hover{transform:translateY(-3px);box-shadow:0 12px 26px -16px rgba(15,118,110,.7)}
[data-testid="stMetricValue"]{font-weight:750}
[data-testid="stMetricLabel"]{opacity:.82}
[data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:nth-child(2) [data-testid="stMetric"]{animation-delay:.06s;border-left-color:var(--di-blue)}
[data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:nth-child(3) [data-testid="stMetric"]{animation-delay:.12s;border-left-color:var(--di-teal2)}
[data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:nth-child(4) [data-testid="stMetric"]{animation-delay:.18s;border-left-color:var(--di-amber)}
[data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:nth-child(5) [data-testid="stMetric"]{animation-delay:.24s;border-left-color:var(--di-violet)}

/* ---- controls ---- */
[data-testid="stBaseButton-primary"]{background:linear-gradient(135deg,#0F766E,#14B8A6);border:0;color:#fff;font-weight:650;
  box-shadow:0 8px 18px -10px rgba(15,118,110,.9);transition:transform .15s ease,box-shadow .15s ease,filter .15s ease}
[data-testid="stBaseButton-primary"]:hover:not(:disabled){transform:translateY(-2px);filter:brightness(1.06);box-shadow:0 14px 24px -12px rgba(15,118,110,.95)}
[data-testid="stBaseButton-primary"]:active:not(:disabled){transform:translateY(0)}
[data-testid="stBaseButton-secondary"],[data-testid="stBaseButton-secondaryFormSubmit"],[data-testid="stDownloadButton"] button{border-radius:10px;transition:transform .15s ease,border-color .15s ease,color .15s ease}
[data-testid="stBaseButton-secondary"]:hover,[data-testid="stDownloadButton"] button:hover{transform:translateY(-1px);border-color:var(--di-teal);color:var(--di-teal)}
[data-testid="stFileUploaderDropzone"]{border:2px dashed rgba(15,118,110,.5);border-radius:16px;transition:background-color .2s ease,border-color .2s ease;animation:diPulse 3.6s ease-in-out infinite}
[data-testid="stFileUploaderDropzone"]:hover{background:rgba(20,184,166,.10);border-color:var(--di-teal2)}
[data-baseweb="tab"]{font-weight:600;transition:color .15s ease}
[data-baseweb="tab-highlight"]{background:linear-gradient(90deg,#0F766E,#14B8A6);height:3px;border-radius:3px}
[data-testid="stAlert"]{border-radius:14px;animation:diFadeUp .4s ease both}
[data-testid="stDataFrame"]{border-radius:14px;overflow:hidden;border:1px solid var(--di-line);animation:diFadeUp .5s ease both}
[data-testid="stExpander"]{border-radius:14px;border:1px solid var(--di-line);overflow:hidden}
[data-testid="stForm"]{border-radius:16px;border:1px solid var(--di-line);background:var(--di-card)}

/* ---- sign-in hero ---- */
.di-hero{position:relative;overflow:hidden;border-radius:26px;padding:34px 34px 40px;color:#fff;background:linear-gradient(135deg,#0B2B40 0%,#0F766E 60%,#14B8A6 115%);
  background-size:200% 200%;animation:diGradient 16s ease infinite,diFadeUp .7s ease both;box-shadow:0 24px 50px -24px rgba(11,43,64,.8);min-height:430px}
.di-hero .di-top{display:flex;gap:14px;align-items:center;position:relative;z-index:1}
.di-hero .di-brand{font-size:1.45rem;font-weight:800;color:#fff !important;line-height:1.1}
.di-hero .di-prov{display:flex;gap:7px;align-items:center;margin-top:5px;font-weight:600;font-size:.95rem;color:#CCFBF1 !important}
.di-hero .di-h{position:relative;z-index:1;font-size:2.05rem;font-weight:800;line-height:1.15;margin:34px 0 10px;color:#fff !important;max-width:30rem}
.di-hero .di-p{position:relative;z-index:1;font-size:1.02rem;color:rgba(255,255,255,.88) !important;max-width:31rem}
.di-chips{position:relative;z-index:1;display:flex;flex-wrap:wrap;gap:9px;margin-top:22px}
.di-chip{display:inline-flex;gap:7px;align-items:center;padding:7px 13px;border-radius:999px;font-size:.86rem;font-weight:600;color:#fff !important;
  background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.28);animation:diFloat 6s ease-in-out infinite}
.di-chip:nth-child(2){animation-delay:.8s} .di-chip:nth-child(3){animation-delay:1.6s} .di-chip:nth-child(4){animation-delay:2.4s}
.di-hero .di-ecg{position:absolute;left:0;right:0;bottom:8px;width:100%;height:78px;color:#fff;opacity:.26;pointer-events:none}
.di-signin-title{font-size:1.35rem;font-weight:750;margin:6px 0 2px}
.di-muted{opacity:.72;font-size:.92rem}

/* ---- root cause: status pills, evidence, action cards ---- */
.di-st{display:inline-flex;gap:6px;align-items:center;font-size:.76rem;font-weight:700;padding:3px 10px;border-radius:999px;white-space:nowrap;border:1px solid transparent}
.di-st::before{content:"";width:8px;height:8px;border-radius:50%;background:currentColor}
.di-st.supported{color:#047857;background:rgba(5,150,105,.13);border-color:rgba(5,150,105,.4)}
.di-st.possible{color:#1D4ED8;background:rgba(37,99,235,.11);border-color:rgba(37,99,235,.38)}
.di-st.insufficient{color:#B45309;background:rgba(217,119,6,.13);border-color:rgba(217,119,6,.42)}
.di-st.contradicted{color:#B91C1C;background:rgba(220,38,38,.10);border-color:rgba(220,38,38,.38)}
.di-st.neutral{color:#475569;background:rgba(100,116,139,.12);border-color:rgba(100,116,139,.35)}
.di-hyp{border:1px solid var(--di-line);border-left:5px solid var(--di-teal);border-radius:14px;padding:14px 16px;margin:8px 0 12px;background:var(--di-card);animation:diFadeUp .4s ease both}
.di-hyp.supported{border-left-color:#059669}.di-hyp.possible{border-left-color:#2563EB}.di-hyp.insufficient{border-left-color:#D97706}.di-hyp.contradicted{border-left-color:#DC2626}
.di-hyp .di-hid{font-size:.74rem;font-weight:700;letter-spacing:.05em;opacity:.65;margin-left:8px}
.di-hyp .di-stmt{font-size:1.04rem;font-weight:600;margin:8px 0 2px;line-height:1.35}
.di-ev{width:100%;border-collapse:collapse;margin:8px 0 2px;font-size:.9rem}
.di-ev td{padding:6px 8px;border-top:1px solid var(--di-line);vertical-align:top}
.di-ev .m{width:26px;text-align:center;font-weight:800}
.di-ev .ok .m{color:#047857}.di-ev .bad .m{color:#B91C1C}.di-ev .unk .m{color:#B45309}.di-ev .ctx .m{opacity:.5}
.di-ev .v{opacity:.85}.di-ev .w{white-space:nowrap;font-size:.78rem;font-weight:700;opacity:.8;text-align:right}
.di-miss{margin:6px 0 0;padding-left:1.1rem;font-size:.9rem}
.di-miss li{margin:2px 0}
.di-act{display:flex;gap:12px;border:1px solid var(--di-line);border-radius:14px;padding:12px 14px;margin:8px 0;background:var(--di-card);animation:diFadeUp .4s ease both}
.di-act .n{flex:0 0 auto;width:28px;height:28px;border-radius:50%;display:grid;place-items:center;font-weight:750;font-size:.85rem;color:#fff;background:linear-gradient(135deg,var(--di-teal),var(--di-teal2))}
.di-act .t{font-weight:650;line-height:1.3}.di-act .d{font-size:.9rem;opacity:.85;margin-top:3px}.di-act .why{font-size:.82rem;opacity:.65;margin-top:5px}
.di-tag{display:inline-block;font-size:.68rem;font-weight:700;letter-spacing:.04em;text-transform:uppercase;padding:1px 8px;border-radius:999px;margin:4px 6px 0 0;
  background:rgba(100,116,139,.14);color:#334155;border:1px solid rgba(100,116,139,.3)}
.di-tag.draft{background:rgba(124,58,237,.12);color:#6D28D9;border-color:rgba(124,58,237,.4)}
.di-tag.map{background:rgba(217,119,6,.12);color:#92400E;border-color:rgba(217,119,6,.4)}
.di-review{display:flex;gap:10px;align-items:flex-start;padding:11px 14px;border-radius:12px;font-size:.9rem;margin:0 0 14px;
  background:rgba(124,58,237,.09);border:1px solid rgba(124,58,237,.3)}

@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation:none !important;transition:none !important}
  .di-ecg path{stroke-dashoffset:0 !important}
}
</style>
"""


def esc(value: object) -> str:
    """HTML-escape a data value for the HTML helpers below, and collapse its whitespace. A newline-blank-newline inside a value
    would otherwise end the HTML block, and everything after it would be read as Markdown (links, images)."""
    return html.escape(" ".join(str(value).split()))


def inject_css() -> None:
    """Call once per script run (from main.py) so every page is styled."""
    st.markdown(CSS, unsafe_allow_html=True)


def page_banner(icon_name: str, title: str, subtitle: str = "") -> None:
    st.markdown(
        '<div class="di-banner"><div class="di-badge">{ic}</div><div class="di-text">'
        '<div class="di-title" role="heading" aria-level="1">{t}</div>{s}</div>{ecg}</div>'.format(
            ic=icon(icon_name, 28), t=esc(title),
            s='<div class="di-sub">{}</div>'.format(esc(subtitle)) if subtitle else "", ecg=ecg_svg()),
        unsafe_allow_html=True)


def sign_in_hero(provider: str) -> None:
    st.markdown(
        '<div class="di-hero"><div class="di-top">{mark}<div><div class="di-brand">{app}</div>'
        '<div class="di-prov">{hosp}<span>{prov}</span></div></div></div>'
        '<div class="di-h">Know why claims are denied, and what to do next.</div>'
        '<div class="di-p">Validate denial files, classify CARC and RARC codes, and keep a person in the loop before any appeal or resubmission.</div>'
        '<div class="di-chips"><span class="di-chip">{i1}Upload &amp; validate</span><span class="di-chip">{i2}Classify CARC / RARC</span>'
        '<span class="di-chip">{i3}Evidence first</span><span class="di-chip">{i4}Human review required</span></div>{ecg}</div>'.format(
            mark=logo_mark_svg(52), app=esc(config.APP_NAME), hosp=icon("hospital", 18), prov=esc(provider),
            i1=icon("upload", 16), i2=icon("classify", 16), i3=icon("search", 16), i4=icon("people", 16), ecg=ecg_svg()),
        unsafe_allow_html=True)


def user_card(display_name: str, username: str, role: str) -> None:
    initials = "".join(part[0] for part in display_name.split()[:2]).upper() or username[:2].upper()
    safe_role = role if role in ("admin", "analyst", "reviewer") else "analyst"
    st.markdown(
        '<div class="di-user"><div class="di-avatar">{i}</div><div style="min-width:0"><div class="di-name">{n}</div>'
        '<span class="di-pill {r}">{r}</span></div></div>'.format(
            i=esc(initials), n=esc(display_name), r=safe_role),
        unsafe_allow_html=True)


def synthetic_notice() -> None:
    st.markdown('<div class="di-safe">{}<div><b>Synthetic / de-identified data only.</b><br>Do not upload patient information.</div></div>'
                .format(icon("lock", 18)), unsafe_allow_html=True)


_STATUS_TEXT = {"supported": "Supported by claim data", "possible": "Possible", "insufficient": "Insufficient evidence",
                "contradicted": "Contradicted by claim data"}


def status_pill(status: str) -> str:
    """A coloured pill with the status in words (never colour alone)."""
    key = status if status in _STATUS_TEXT else "neutral"
    return '<span class="di-st {k}">{t}</span>'.format(k=key, t=esc(_STATUS_TEXT.get(status, status or "n/a")))


def human_review_banner() -> None:
    st.markdown('<div class="di-review">{}<div><b>Suggestions only.</b> Every cause and next step below is a hypothesis for a person '
                'to check. Nothing is appealed, corrected or submitted by this tool.</div></div>'.format(icon("people", 20)),
                unsafe_allow_html=True)


def evidence_table(items) -> str:
    """HTML table of evidence rows (dicts as stored by the root-cause service). Mark + word, so not colour only."""
    rows = []
    for e in items:
        kind, result = e["kind"], e["result"]
        if kind == "context":
            cls, mark, word = "ctx", "•", "context"
        elif result is None:
            cls, mark, word = "unk", "?", "could not check"
        elif (kind == "supports") == bool(result):
            cls, mark, word = "ok", "✓", "supports" if kind == "supports" else "no conflict"
        else:
            cls, mark, word = "bad", "✗", "does not hold" if kind == "supports" else "conflicts"
        rows.append('<tr class="{c}"><td class="m" aria-hidden="true">{m}</td><td>{l}</td><td class="v">{a}</td>'
                    '<td class="w">{w}</td></tr>'.format(c=cls, m=mark, l=esc(e["label"]),
                                                         a=esc(e["actual"]), w=word))
    return '<table class="di-ev">{}</table>'.format("".join(rows)) if rows else ""


def missing_list(items) -> str:
    if not items:
        return ""
    lis = []
    for mi in items:
        label = mi["label"][:1].upper() + mi["label"][1:]
        if mi["type"] == "field":
            lis.append("<li><b>{}</b> &mdash; {}</li>".format(esc(label), esc(mi["why"])))
        elif mi["type"] == "policy":
            lis.append("<li><b>{}</b> &mdash; {} <span class=\"di-muted\">(by design; not something to chase)</span></li>".format(
                esc(label), esc(mi["why"])))
        else:
            lis.append("<li>{} <span class=\"di-muted\">(not in this tool's data)</span></li>".format(esc(label)))
    return '<ul class="di-miss">{}</ul>'.format("".join(lis))


def action_card(n: int, rec) -> str:
    tags = ['<span class="di-tag">Owner: {}</span>'.format(esc(rec["owner"]))]
    if rec["kind"] != "none":
        tags.insert(0, '<span class="di-tag">{}</span>'.format(esc(rec["kind"])))
    if rec["draft_only"]:
        tags.append('<span class="di-tag draft">Draft only - a person reviews and sends</span>')
    if rec["source"] == "mapping":
        tags.append('<span class="di-tag map">Generic playbook step from your mapping</span>')
    return ('<div class="di-act"><div class="n">{n}</div><div><div class="t">{t}</div><div class="d">{d}</div>{tags}'
            '<div class="why">{w}</div></div></div>').format(
        n=n, t=esc(rec["label"]), d=esc(rec["detail"]), tags="".join(tags), w=esc(rec["rationale"]))
