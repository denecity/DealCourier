// Prompts panel: editing, reset, per-prompt model.

// ─── PROMPTS ──────────────────────────────────────
// Model ids offered by the configured backend, fetched once per Prompts load.
let availableModels = [];
let modelsFromProvider = false;

async function loadAvailableModels() {
    try {
        const res = await fetch(API + '/api/models');
        const data = await res.json();
        availableModels = data.models || [];
        modelsFromProvider = !!data.from_provider;
    } catch(e) {
        availableModels = [];
        modelsFromProvider = false;
    }
}

function modelSelectHtml(p) {
    if (!p.model_config_key) return '';
    const current = p.configured_model || '';
    // An empty configured value means "inherit" — show what it resolves to.
    const options = ['<option value=""' + (current ? '' : ' selected') + '>'
        + (p.effective_model ? 'Inherit (' + esc(p.effective_model) + ')' : 'Inherit')
        + '</option>'];
    availableModels.forEach(m => {
        options.push('<option value="' + esc(m) + '"' + (m === current ? ' selected' : '')
            + '>' + esc(m) + '</option>');
    });
    // The provider may not list a model that's already configured, or the
    // /models call may have failed entirely — never drop the active selection.
    if (current && !availableModels.includes(current)) {
        options.push('<option value="' + esc(current) + '" selected>' + esc(current) + '</option>');
    }
    const hint = modelsFromProvider ? '' : ' (provider list unavailable)';
    return '<div style="display:flex;align-items:center;gap:8px;margin-top:10px">'
        + '<label style="font-size:12px;color:var(--text-dim);white-space:nowrap">Model'
        + '<span title="Writes ' + esc(p.model_config_key) + ' to config.yaml"> &#9432;</span></label>'
        + '<select data-prev="' + esc(current) + '" onchange="setPromptModel(' + p.id + ', this.value, this)" '
        + 'style="background:var(--bg);border:1px solid var(--border);color:var(--text);'
        + 'padding:6px 10px;border-radius:6px;font-size:12px;max-width:420px">'
        + options.join('') + '</select>'
        + '<span style="font-size:11px;color:var(--text-dim)">' + esc(p.model_config_key) + hint + '</span>'
        + '</div>';
}

async function setPromptModel(id, model, el) {
    const prev = el.dataset.prev || '';
    el.disabled = true;
    try {
        const res = await fetch(API + '/api/prompts/' + id + '/model', {
            method: 'PUT', headers: {'Content-Type':'application/json'},
            body: JSON.stringify({ model })
        });
        const data = await res.json();
        if (data.error) {
            alert('Failed to set model: ' + data.error);
            el.value = prev;
        }
    } catch(e) {
        alert('Failed to set model: ' + e);
        el.value = prev;
    }
    el.disabled = false;
    loadPrompts();
}

async function loadPrompts() {
    await loadAvailableModels();
    const res = await fetch(API + '/api/prompts');
    const prompts = await res.json();
    const container = document.getElementById('prompts-container');

    container.innerHTML = prompts.map(p => `
        <div class="card">
            <div class="card-header">
                <div>
                    <div class="card-title">${esc(p.name)}</div>
                    <div style="font-size:13px;color:var(--text-dim);margin-top:2px">${esc(p.description||'')}</div>
                </div>
                <div style="display:flex;gap:6px;align-items:center">
                    ${p.customized ? '<span class="badge badge-yellow" title="Edited by you. Startup no longer overwrites this prompt with the shipped default.">Customized</span>' : ''}
                    <button class="btn btn-sm" onclick="editPrompt(${p.id})">Edit</button>
                    ${p.customized && p.has_default ? '<button class="btn btn-sm btn-danger" onclick="resetPrompt(' + p.id + ')">Reset</button>' : ''}
                </div>
            </div>
            ${modelSelectHtml(p)}
        </div>
    `).join('');
}

async function resetPrompt(id) {
    if (!confirm('Discard your edits and restore the prompt DealCourier ships with?')) return;
    const res = await fetch(API + '/api/prompts/' + id + '/reset', { method: 'POST' });
    const data = await res.json();
    if (data.error) alert('Failed: ' + data.error);
    loadPrompts();
}

async function editPrompt(id) {
    const res = await fetch(API + '/api/prompts/' + id);
    const p = await res.json();
    document.getElementById('pr-edit-id').value = p.id;
    document.getElementById('prompt-modal-title').textContent = 'Edit: ' + p.name;
    document.getElementById('pr-description').value = p.description || '';
    document.getElementById('pr-system').value = p.system_prompt || '';
    document.getElementById('pr-template').value = p.user_prompt_template || '';
    document.getElementById('prompt-test-result').style.display = 'none';
    openModal('prompt-modal');
}

async function savePrompt() {
    const id = document.getElementById('pr-edit-id').value;
    const body = {
        description: document.getElementById('pr-description').value,
        system_prompt: document.getElementById('pr-system').value,
        user_prompt_template: document.getElementById('pr-template').value,
    };
    await fetch(API + '/api/prompts/' + id, {
        method: 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)
    });
    closeModal('prompt-modal');
    loadPrompts();
}

async function testPrompt() {
    const id = document.getElementById('pr-edit-id').value;
    const resultDiv = document.getElementById('prompt-test-result');
    const output = document.getElementById('prompt-test-output');
    resultDiv.style.display = 'block';
    output.textContent = 'Running test...';

    const res = await fetch(API + '/api/prompts/' + id + '/test', {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({
            sample_data: {
                title: "NVIDIA RTX 4060 8GB Gaming GPU",
                description: "Barely used RTX 4060, works perfectly. Original packaging included.",
                price: 200,
                filters: ["Is this a standalone GPU?"],
                product_context: "",
                name: "RTX 4060",
                specific_prompt: "", general_prompt: "",
                specific_count: 5, general_count: 5,
            }
        })
    });
    const data = await res.json();
    output.textContent = JSON.stringify(data, null, 2);
}
