(() => {
    const $ = (selector) => document.querySelector(selector);
    const state = { data: null };

    function node(tag, text, className) {
        const element = document.createElement(tag);
        if (text !== undefined) element.textContent = text;
        if (className) element.className = className;
        return element;
    }
    function button(label, className, handler) {
        const element = node('button', label, 'hub-button ' + (className || ''));
        element.type = 'button'; element.addEventListener('click', handler); return element;
    }
    async function request(url, options) {
        const response = await fetch(url, options);
        const payload = await response.json();
        if (!response.ok || payload.status !== 'SUCCESS') throw new Error(payload.message || 'Request failed.');
        return payload;
    }
    function setStatus(text, error) { const el = $('#hub-status'); el.textContent = text; el.classList.toggle('error', !!error); }
    function formatTime(value) { return value ? new Date(value).toLocaleString() : '—'; }

    function renderSummary(summary) {
        const container = $('#summary'); container.replaceChildren();
        [['CATALOGED',summary.cataloged],['IMPLEMENTED',summary.implemented],['CONFIGURED',summary.configured],['HEALTHY',summary.healthy],['NEEDS SETUP',summary.needs_setup],['DEGRADED',summary.degraded]].forEach(([label,value]) => {
            const card = node('div', undefined, 'metric'); card.append(node('b', String(value)), node('span', label)); container.append(card);
        });
    }
    function renderNotices(notices) {
        const container = $('#notices'); container.replaceChildren();
        if (!notices.length) { container.append(node('p', 'No API notices recorded.', 'empty')); return; }
        notices.forEach((notice) => {
            const box = node('article', undefined, 'notice'); const copy = node('div');
            copy.append(node('p', notice.message)); const meta = node('p', formatTime(notice.updated_at));
            const link = node('a', ' Provider documentation'); link.href = notice.docs_url; link.target = '_blank'; link.rel = 'noreferrer'; meta.append(link); copy.append(meta); box.append(copy);
            if (!notice.acknowledged) box.append(button('ACKNOWLEDGE', 'subtle', async () => { await action(`/api/api-hub/notifications/${encodeURIComponent(notice.issue_key)}/acknowledge`, {}); }));
            else box.append(node('span', 'ACKNOWLEDGED', 'state HEALTHY'));
            container.append(box);
        });
    }
    function metadataRow(list, label, value) { list.append(node('dt', label), node('dd', value || '—')); }
    function renderProvider(provider) {
        const card = node('article', undefined, 'provider'); const head = node('div', undefined, 'provider-head'); const title = node('div');
        title.append(node('h3', provider.name), node('div', provider.category + ' · ' + provider.capabilities.join(', '), 'category'));
        head.append(title, node('span', provider.health_state.replaceAll('_',' '), 'state ' + provider.health_state)); card.append(head);
        const info = node('dl', undefined, 'metadata');
        metadataRow(info, 'AUTH', provider.auth + (provider.configured ? ' · configured' : ' · not configured'));
        metadataRow(info, 'CREDENTIAL', provider.credential || (provider.auth === 'NONE' ? 'Not required' : 'Not configured'));
        metadataRow(info, 'LAST CHECK', formatTime(provider.last_checked)); metadataRow(info, 'LAST SUCCESS', formatTime(provider.last_success));
        const docs = node('a', 'Open official documentation'); docs.href = provider.docs_url; docs.target = '_blank'; docs.rel = 'noreferrer';
        const docsCell = node('dd'); docsCell.append(docs); info.append(node('dt','DOCUMENTATION'), docsCell); card.append(info);
        card.append(node('p', provider.detail || provider.renewal_note || 'No diagnostic recorded.', 'detail'));
        const controls = node('div', undefined, 'provider-controls');
        const enabled = document.createElement('input'); enabled.type = 'checkbox'; enabled.checked = provider.enabled; enabled.id = 'enabled-' + provider.id;
        const enabledLabel = node('label', 'Enabled'); enabledLabel.htmlFor = enabled.id; enabled.addEventListener('change', async () => { await action(`/api/api-hub/providers/${provider.id}/enabled`, {enabled: enabled.checked}); }); controls.append(enabled, enabledLabel);
        const priority = document.createElement('input'); priority.type='number'; priority.min='1'; priority.max='1000'; priority.value=provider.priority; priority.title='Lower number is selected first'; controls.append(node('label','Priority'), priority);
        controls.append(button('SET', 'subtle', async () => { await action(`/api/api-hub/providers/${provider.id}/priority`, {priority:Number(priority.value)}); }));
        if (provider.implemented) controls.append(button('TEST SAFELY', 'subtle', async () => { await action(`/api/api-hub/providers/${provider.id}/health`, {}); }));
        card.append(controls);
        if (provider.credential_managed_here) {
            const row = node('div', undefined, 'credential-row'); const secret = document.createElement('input'); secret.type='password'; secret.autocomplete='new-password'; secret.placeholder='Paste credential to configure'; secret.setAttribute('aria-label', provider.name + ' credential');
            row.append(secret, button('SAVE CREDENTIAL', '', async () => { const value = secret.value; if (!value) { setStatus('Paste a credential first.', true); return; } try { await action(`/api/api-hub/providers/${provider.id}/credential`, {credential:value}); } finally { secret.value=''; } }));
            if (provider.configured) row.append(button('REMOVE', 'danger', async () => { if (window.confirm(`Remove the ${provider.name} credential from this device?`)) await removeCredential(provider.id); }));
            card.append(row);
        }
        return card;
    }
    function renderProviders(providers) { const container=$('#providers'); container.replaceChildren(); providers.forEach(provider => container.append(renderProvider(provider))); }
    function render(data) { state.data=data; renderSummary(data.summary); renderNotices(data.notifications); renderProviders(data.providers); }
    async function load() { setStatus('REFRESHING LIVE API STATE…'); try { const data=await request('/api/api-hub'); render(data); setStatus(`REGISTRY READY · ${data.summary.cataloged} CATALOGED · ${data.summary.implemented} IMPLEMENTED`); } catch (error) { setStatus(error.message, true); } }
    async function action(url, body) { try { setStatus('UPDATING API STATE…'); const payload=await request(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}); if (payload.provider) { await load(); } else if (payload.notifications) { await load(); } } catch(error) { setStatus(error.message,true); } }
    async function removeCredential(providerId) { try { setStatus('REMOVING CREDENTIAL…'); await request(`/api/api-hub/providers/${providerId}/credential`,{method:'DELETE'}); await load(); } catch(error) { setStatus(error.message,true); } }
    $('#refresh-btn').addEventListener('click', load); load();
})();
