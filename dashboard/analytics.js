/*
 * Lightweight, privacy-friendly analytics loader shared by all dashboard pages.
 *
 * To activate client-side web analytics (pageviews, referrers, UTM campaigns):
 *   - PostHog:    set POSTHOG_KEY (e.g. "phc_...") and optionally POSTHOG_HOST
 *   - Cloudflare: set CF_BEACON_TOKEN (from Cloudflare Web Analytics)
 *
 * Server-side query telemetry (active tabs, filters, hashed visitor counts) is
 * already recorded in CloudWatch Logs by /api/query with zero cookies.
 */
(function () {
  const CONFIG = {
    POSTHOG_KEY: '',
    POSTHOG_HOST: 'https://us.i.posthog.com',
    CF_BEACON_TOKEN: '',
  };

  // Preserve UTM campaign attribution across tab switches within the session.
  try {
    const params = new URLSearchParams(window.location.search);
    const utmKeys = ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content'];
    utmKeys.forEach((k) => {
      const v = params.get(k);
      if (v) sessionStorage.setItem('ct_' + k, v);
    });
  } catch (_) {
    // Ignore storage errors in restricted browsing contexts.
  }

  if (CONFIG.CF_BEACON_TOKEN) {
    const s = document.createElement('script');
    s.defer = true;
    s.src = 'https://static.cloudflareinsights.com/beacon.min.js';
    s.setAttribute('data-cf-beacon', JSON.stringify({ token: CONFIG.CF_BEACON_TOKEN }));
    document.head.appendChild(s);
  }

  if (CONFIG.POSTHOG_KEY) {
    /* eslint-disable */
    !function(t,e){var o,n,p,r;e.__SV||(window.posthog=e,e._i=[],e.init=function(i,s,a){function g(t,e){var o=e.split(".");2==o.length&&(t=t[o[0]],e=o[1]),t[e]=function(){t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}(p=t.createElement("script")).type="text/javascript",p.crossOrigin="anonymous",p.async=!0,p.src=s.api_host.replace(".i.posthog.com","-assets.i.posthog.com")+"/static/array.js",(r=t.getElementsByTagName("script")[0]).parentNode.insertBefore(p,r);var u=e;for(void 0!==a?u=e[a]=[]:a="posthog",u.people=u.people||[],u.toString=function(t){var e="posthog";return"posthog"!==a&&(e+="."+a),t||(e+=" (stub)"),e},u.people.toString=function(){return u.toString(1)+".people (stub)"},o="init capture register register_once identify alias people.set people.set_once reset".split(" "),n=0;n<o.length;n++)g(u,o[n]);e._i.push([i,s,a])},e.__SV=1)}(document,window.posthog||[]);
    /* eslint-enable */
    window.posthog.init(CONFIG.POSTHOG_KEY, {
      api_host: CONFIG.POSTHOG_HOST,
      person_profiles: 'identified_only',
      capture_pageview: true,
      capture_pageleave: true,
    });
  }
})();
