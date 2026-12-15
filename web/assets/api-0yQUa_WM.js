var j=Object.defineProperty;var O=(e,t,o)=>t in e?j(e,t,{enumerable:!0,configurable:!0,writable:!0,value:o}):e[t]=o;var f=(e,t,o)=>O(e,typeof t!="symbol"?t+"":t,o);import{r as i,j as h}from"./react-o3_0AyFR.js";(function(){const t=document.createElement("link").relList;if(t&&t.supports&&t.supports("modulepreload"))return;for(const r of document.querySelectorAll('link[rel="modulepreload"]'))s(r);new MutationObserver(r=>{for(const n of r)if(n.type==="childList")for(const a of n.addedNodes)a.tagName==="LINK"&&a.rel==="modulepreload"&&s(a)}).observe(document,{childList:!0,subtree:!0});function o(r){const n={};return r.integrity&&(n.integrity=r.integrity),r.referrerPolicy&&(n.referrerPolicy=r.referrerPolicy),r.crossOrigin==="use-credentials"?n.credentials="include":r.crossOrigin==="anonymous"?n.credentials="omit":n.credentials="same-origin",n}function s(r){if(r.ep)return;r.ep=!0;const n=o(r);fetch(r.href,n)}})();const g="jh.locale",u=new Set;function y(){try{return localStorage.getItem(g)==="en"?"en":"zh-CN"}catch{return"zh-CN"}}let c=y();document.documentElement.lang=c;function w(e){c!==e&&(c=e,document.documentElement.lang=e,u.forEach(t=>t()))}function m(e){(e.key===g||e.key===null)&&w(y())}function v(e){return u.size||window.addEventListener("storage",m),u.add(e),()=>{u.delete(e),u.size||window.removeEventListener("storage",m)}}function C(){const e=c==="en"?"zh-CN":"en";w(e);try{localStorage.setItem(g,e)}catch{return}}const A=()=>c,N=()=>i.useSyncExternalStore(v,A),T=(e,t)=>c==="en"?t:e;/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const P=e=>e.replace(/([a-z0-9])([A-Z])/g,"$1-$2").toLowerCase(),x=(...e)=>e.filter((t,o,s)=>!!t&&t.trim()!==""&&s.indexOf(t)===o).join(" ").trim();/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */var S={xmlns:"http://www.w3.org/2000/svg",width:24,height:24,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",strokeWidth:2,strokeLinecap:"round",strokeLinejoin:"round"};/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const M=i.forwardRef(({color:e="currentColor",size:t=24,strokeWidth:o=2,absoluteStrokeWidth:s,className:r="",children:n,iconNode:a,...b},E)=>i.createElement("svg",{ref:E,...S,width:t,height:t,stroke:e,strokeWidth:s?Number(o)*24/Number(t):o,className:x("lucide",r),...b},[...a.map(([k,L])=>i.createElement(k,L)),...Array.isArray(n)?n:[n]]));/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const p=(e,t)=>{const o=i.forwardRef(({className:s,...r},n)=>i.createElement(M,{ref:n,iconNode:t,className:x(`lucide-${P(e)}`,s),...r}));return o.displayName=`${e}`,o};/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const B=p("EyeOff",[["path",{d:"M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49",key:"ct8e1f"}],["path",{d:"M14.084 14.158a3 3 0 0 1-4.242-4.242",key:"151rxh"}],["path",{d:"M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143",key:"13bj9a"}],["path",{d:"m2 2 20 20",key:"1ooewy"}]]);/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const J=p("Eye",[["path",{d:"M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0",key:"1nclc0"}],["circle",{cx:"12",cy:"12",r:"3",key:"1v7zrd"}]]);/**
 * @license lucide-react v0.468.0 - ISC
 *
 * This source code is licensed under the ISC license.
 * See the LICENSE file in the root directory of this source tree.
 */const z=p("Languages",[["path",{d:"m5 8 6 6",key:"1wu5hv"}],["path",{d:"m4 14 6-6 2-3",key:"1k1g8d"}],["path",{d:"M2 5h12",key:"or177f"}],["path",{d:"M7 2h1",key:"1t2jsx"}],["path",{d:"m22 22-5-10-5 10",key:"don7ne"}],["path",{d:"M14 18h6",key:"1m8k6r"}]]);function U({variant:e,onSelect:t}){const o=N()==="en",s=o?"简体中文":"English",r=o?"Switch to 简体中文":"切换到 English",n={rail:"grid h-8 w-[38px] place-items-center",menu:"flex h-11 items-center gap-2 px-3 text-[12px]",login:"ml-auto flex min-h-8 items-center gap-1.5 px-2 text-[11.5px]"};return h.jsxs("button",{type:"button","aria-label":r,title:r,className:`${n[e]} rounded-lg text-tx3 transition-colors hover:bg-accent/10 hover:text-tx`,onClick:()=>{C(),t==null||t()},children:[h.jsx(z,{size:16,strokeWidth:1.7,"aria-hidden":!0}),e!=="rail"&&h.jsx("span",{lang:o?"zh-CN":"en",children:s})]})}class d extends Error{constructor(o,s){super(s);f(this,"status");f(this,"detail");this.status=o,this.detail=s}}function $(){const e=window.__demoFetch;return typeof e=="function"?e:null}async function l(e,t={}){const o={method:t.method??"GET",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Requested-With":"jinghong",...t.headers??{}}};t.signal&&(o.signal=t.signal),t.body!==void 0&&(o.body=JSON.stringify(t.body));const s=$(),r=s?await s(e,o):await fetch(e,o);if(r.status===401){const a=location.pathname+location.search;throw location.replace("/login"+(a&&a!=="/"?"?next="+encodeURIComponent(a):"")),new d(401,T("会话已过期，正在跳转登录…","Session expired. Redirecting to sign-in…"))}if(t.raw){if(!r.ok)throw new d(r.status,`HTTP ${r.status}`);return await r.blob()}const n=await r.json().catch(()=>({}));if(!r.ok){const a=(n==null?void 0:n.detail)||(n==null?void 0:n.error)||`HTTP ${r.status}`;throw new d(r.status,typeof a=="string"?a:JSON.stringify(a))}return n}const I=(e,t)=>l(e,{signal:t}),R=(e,t)=>l(e,{method:"POST",body:t}),_=(e,t)=>l(e,{method:"PATCH",body:t}),F=(e,t)=>l(e,{method:"PUT",body:t}),H=e=>l(e,{method:"DELETE"});function K(e,t){if(Array.isArray(e))return e;if(e&&typeof e=="object")for(const o of t){const s=e[o];if(Array.isArray(s))return s}return[]}const D=Object.freeze(Object.defineProperty({__proto__:null,ApiError:d,api:l,del:H,get:I,listOf:K,patch:_,post:R,put:F},Symbol.toStringTag,{value:"Module"}));export{d as A,B as E,U as L,J as a,T as b,p as c,I as d,H as e,_ as f,A as g,F as h,z as i,l as j,D as k,K as l,R as p,C as t,N as u};
