var O=Object.defineProperty;var T=(e,t,r)=>t in e?O(e,t,{enumerable:!0,configurable:!0,writable:!0,value:r}):e[t]=r;var h=(e,t,r)=>T(e,typeof t!="symbol"?t+"":t,r);import{r as c,j as g}from"./react-o3_0AyFR.js";(function(){const t=document.createElement("link").relList;if(t&&t.supports&&t.supports("modulepreload"))return;for(const n of document.querySelectorAll('link[rel="modulepreload"]'))s(n);new MutationObserver(n=>{for(const o of n)if(o.type==="childList")for(const i of o.addedNodes)i.tagName==="LINK"&&i.rel==="modulepreload"&&s(i)}).observe(document,{childList:!0,subtree:!0});function r(n){const o={};return n.integrity&&(o.integrity=n.integrity),n.referrerPolicy&&(o.referrerPolicy=n.referrerPolicy),n.crossOrigin==="use-credentials"?o.credentials="include":n.crossOrigin==="anonymous"?o.credentials="omit":o.credentials="same-origin",o}function s(n){if(n.ep)return;n.ep=!0;const o=r(n);fetch(n.href,o)}})();const m="jh.locale",f=new Set;function w(){try{return typeof window>"u"||typeof window.localStorage>"u"?"zh-CN":window.localStorage.getItem(m)==="en"?"en":"zh-CN"}catch{return"zh-CN"}}let l=w();typeof document<"u"&&(document.documentElement.lang=l);function x(e){l!==e&&(l=e,typeof document<"u"&&(document.documentElement.lang=e),f.forEach(t=>t()))}function y(e){(e.key===m||e.key===null)&&x(w())}function S(e){return!f.size&&typeof window<"u"&&window.addEventListener("storage",y),f.add(e),()=>{f.delete(e),!f.size&&typeof window<"u"&&window.removeEventListener("storage",y)}}function v(){const e=l==="en"?"zh-CN":"en";x(e);try{typeof window<"u"&&typeof window.localStorage<"u"&&window.localStorage.setItem(m,e)}catch{return}}const N=()=>l,P=()=>c.useSyncExternalStore(S,N),b=(e,t)=>l==="en"?t:e;/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const A=e=>e.replace(/([a-z0-9])([A-Z])/g,"$1-$2").toLowerCase(),k=(...e)=>e.filter((t,r,s)=>!!t&&t.trim()!==""&&s.indexOf(t)===r).join(" ").trim();/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */var M={xmlns:"http://www.w3.org/2000/svg",width:24,height:24,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",strokeWidth:2,strokeLinecap:"round",strokeLinejoin:"round"};/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const R=c.forwardRef(({color:e="currentColor",size:t=24,strokeWidth:r=2,absoluteStrokeWidth:s,className:n="",children:o,iconNode:i,...a},C)=>c.createElement("svg",{ref:C,...M,width:t,height:t,stroke:e,strokeWidth:s?Number(r)*24/Number(t):r,className:k("lucide",n),...a},[...i.map(([L,j])=>c.createElement(L,j)),...Array.isArray(o)?o:[o]]));/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const p=(e,t)=>{const r=c.forwardRef(({className:s,...n},o)=>c.createElement(R,{ref:o,iconNode:t,className:k(`lucide-${A(e)}`,s),...n}));return r.displayName=`${e}`,r};/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const J=p("Check",[["path",{d:"M20 6 9 17l-5-5",key:"1gmf2c"}]]);/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const K=p("EyeOff",[["path",{d:"M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",key:"ct8e1f"}],["path",{d:"M14.084 14.158a3 3 0 0 1-4.242-4.242",key:"151rxh"}],["path",{d:"M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",key:"13bj9a"}],["path",{d:"m2 2 20 20",key:"1ooewy"}]]);/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const X=p("Eye",[["path",{d:"M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0",key:"1nclc0"}],["circle",{cx:"12",cy:"12",r:"3",key:"1v7zrd"}]]);/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const z=p("Languages",[["path",{d:"m5 8 6 6",key:"1wu5hv"}],["path",{d:"m4 14 6-6 2-3",key:"1k1g8d"}],["path",{d:"M2 5h12",key:"or177f"}],["path",{d:"M7 2h1",key:"1t2jsx"}],["path",{d:"m22 22-5-10-5 10",key:"don7ne"}],["path",{d:"M14 18h6",key:"1m8k6r"}]]);function D({variant:e,onSelect:t}){const r=P()==="en",s=r?"简体中文":"English",n=r?"Switch to 简体中文":"切换到 English",o={rail:"grid h-8 w-[38px] place-items-center",menu:"flex h-11 items-center gap-2 px-3 text-[12px]",login:"ml-auto flex min-h-8 items-center gap-1.5 px-2 text-[11.5px]"};return g.jsxs("button",{type:"button","aria-label":n,title:n,className:`${o[e]} rounded-lg text-tx3 transition-colors hover:bg-accent/10 hover:text-tx`,onClick:()=>{v(),t==null||t()},children:[g.jsx(z,{size:16,strokeWidth:1.7,"aria-hidden":!0}),e!=="rail"&&g.jsx("span",{lang:r?"zh-CN":"en",children:s})]})}class d extends Error{constructor(r,s){super(s);h(this,"status");h(this,"detail");this.status=r,this.detail=s}}function E(){const e=window.__demoFetch;return typeof e=="function"?e:null}async function u(e,t={}){const r={method:t.method??"GET",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Requested-With":"jinghong",...t.headers??{}}};t.signal&&(r.signal=t.signal),t.body!==void 0&&(r.body=JSON.stringify(t.body));const s=E(),n=s?await s(e,r):await fetch(e,r);if(n.status===401){const i=location.pathname+location.search;throw location.replace("/login"+(i&&i!=="/"?"?next="+encodeURIComponent(i):"")),new d(401,b("会话已过期，正在跳转登录…","Session expired. Redirecting to sign-in…"))}if(t.raw){if(!n.ok)throw new d(n.status,`HTTP ${n.status}`);return await n.blob()}const o=await n.json().catch(()=>({}));if(!n.ok){const i=(o==null?void 0:o.detail)||(o==null?void 0:o.error)||`HTTP ${n.status}`;throw new d(n.status,typeof i=="string"?i:JSON.stringify(i))}return o}const $=(e,t)=>u(e,{signal:t}),I=(e,t)=>u(e,{method:"POST",body:t}),_=(e,t)=>u(e,{method:"PATCH",body:t}),U=(e,t)=>u(e,{method:"PUT",body:t}),F=e=>u(e,{method:"DELETE"});async function H(e,t,r){const s={method:"POST",credentials:"same-origin",headers:{"Content-Type":t.type||"application/octet-stream","X-Upload-Filename":encodeURIComponent(r||"upload.bin"),"X-Requested-With":"jinghong"},body:t},n=E(),o=n?await n(e,s):await fetch(e,s);if(o.status===401){const a=location.pathname+location.search;throw location.replace("/login"+(a&&a!=="/"?"?next="+encodeURIComponent(a):"")),new d(401,b("会话已过期，正在跳转登录…","Session expired. Redirecting to sign-in…"))}const i=await o.json().catch(()=>({}));if(!o.ok){const a=(i==null?void 0:i.detail)||(i==null?void 0:i.error)||`HTTP ${o.status}`;throw new d(o.status,typeof a=="string"?a:JSON.stringify(a))}return i}function W(e,t){if(Array.isArray(e))return e;if(e&&typeof e=="object")for(const r of t){const s=e[r];if(Array.isArray(s))return s}return[]}const G=Object.freeze(Object.defineProperty({__proto__:null,ApiError:d,api:u,del:F,get:$,listOf:W,patch:_,post:I,put:U,uploadBinary:H},Symbol.toStringTag,{value:"Module"}));export{d as A,J as C,K as E,D as L,X as a,b,p as c,$ as d,F as e,_ as f,N as g,U as h,z as i,H as j,u as k,W as l,G as m,I as p,v as t,P as u};
