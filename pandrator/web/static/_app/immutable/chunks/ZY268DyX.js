import{a1 as U,a2 as g,x as $,y as A,a as c,b as n,s as m,g as R,n as j,r as C,f as _,o as u,t as h,j as p}from"./B2CLJv8F.js";async function q(r,i,a){try{await i(r.value)}finally{await U(),r.value=a()??""}}var b=_('<p class="mt-1"> </p>'),E=_(`<div class="rounded-xl border border-[var(--warning)]/40 p-3 text-sm" role="status"><p class="font-semibold">Some recordings use earlier or unverified settings.</p> <!> <!> <p class="mt-1">“Continue unfinished audio” deliberately keeps these recordings. Use
      “Refresh changed audio…” to regenerate them with the current voice and
      settings. Existing takes remain available for playback and selection.</p></div>`);function z(r,i){let a=g(i,"settingsStale",3,0),t=g(i,"identityUnknown",3,0);var v=$(),k=A(v);{var w=o=>{var d=E(),f=m(R(d),2);{var x=e=>{var s=b(),l=u(s);h(()=>p(l,`${a()??""}
        ${a()===1?"block has":"blocks have"} audio from different generation
        settings or an older voice reference.`)),n(e,s)};c(f,e=>{a()&&e(x)})}var y=m(f,2);{var S=e=>{var s=b(),l=u(s);h(()=>p(l,`${t()??""}
        ${t()===1?"older take was":"older takes were"} made with
        earlier settings, or ${t()===1?"its":"their"} saved settings
        could not be verified.`)),n(e,s)};c(y,e=>{t()&&e(S)})}j(2),C(d),n(o,d)};c(k,o=>{(a()||t())&&o(w)})}n(r,v)}export{z as A,q as c};
