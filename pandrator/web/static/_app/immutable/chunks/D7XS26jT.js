import{D as U,i as $,j as A,a as o,s as m,c as R,n as j,r as C,f as _,o as p,t as g,g as u}from"./DoqZ9Pg6.js";import{i as c}from"./BPybCqQc.js";import{p as h}from"./BHEM2VMD.js";async function z(i,s,t){try{await s(i.value)}finally{await U(),i.value=t()??""}}var b=_('<p class="mt-1"> </p>'),D=_(`<div class="rounded-xl border border-[var(--warning)]/40 p-3 text-sm" role="status"><p class="font-semibold">Some recordings use earlier or unverified settings.</p> <!> <!> <p class="mt-1">“Continue unfinished audio” deliberately keeps these recordings. Use
      “Refresh changed audio…” to regenerate them with the current voice and
      settings. Existing takes remain available for playback and selection.</p></div>`);function B(i,s){let t=h(s,"settingsStale",3,0),a=h(s,"identityUnknown",3,0);var v=$(),k=A(v);{var w=n=>{var d=D(),f=m(R(d),2);{var x=e=>{var r=b(),l=p(r);g(()=>u(l,`${t()??""}
        ${t()===1?"block has":"blocks have"} audio from different generation
        settings or an older voice reference.`)),o(e,r)};c(f,e=>{t()&&e(x)})}var y=m(f,2);{var S=e=>{var r=b(),l=p(r);g(()=>u(l,`${a()??""}
        ${a()===1?"older take was":"older takes were"} made with
        earlier settings, or ${a()===1?"its":"their"} saved settings
        could not be verified.`)),o(e,r)};c(y,e=>{a()&&e(S)})}j(2),C(d),o(n,d)};c(k,n=>{(t()||a())&&n(w)})}o(i,v)}export{B as A,z as c};
