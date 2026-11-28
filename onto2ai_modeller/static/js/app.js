/**
 * Onto2AI Modeller - Main Application Logic
 */

let currentClassName = null;
let currentVizMode = 'graph';
let sourceExtractionSeeds = [];
let modelCatalogRequest;

function loadModelCatalog() {
    if (!modelCatalogRequest) {
        modelCatalogRequest = fetch('/static/openai-model-catalog.json').then(response => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        }).catch(error => {
            modelCatalogRequest = undefined;
            throw error;
        });
    }
    return modelCatalogRequest;
}

document.addEventListener('DOMContentLoaded', () => {
    // Initialize
    initGraph();
    setupTabs();
    setupVizTabs();
    setupSearch();
    setupSourceOntology();
    setupChat();
    setupQuery();
    setupToolbar();
    setupSplitters();
    setupStagingSections();
    setupLLM();
    setupModelCatalog();
    setupTheme();
    loadClasses();
    loadRelationships();
    loadIndividuals();
    loadDatatypes();
    loadClassHierarchy();
});

/**
 * Theme Toggle functionality
 */
function setupTheme() {
    const themeToggle = document.getElementById('theme-toggle');
    if (!themeToggle) return;

    // Theme is applied early in index.html to prevent flickering.
    // We just sync the GoJS theme if it's currently light.
    const isLight = document.documentElement.classList.contains('light-mode');
    if (isLight && typeof window.updateGraphTheme === 'function') {
        window.updateGraphTheme(true);
    }

    themeToggle.addEventListener('click', () => {
        const currentlyLight = document.documentElement.classList.toggle('light-mode');
        localStorage.setItem('theme', currentlyLight ? 'light' : 'dark');

        // Sync GoJS diagram if it exists
        if (typeof window.updateGraphTheme === 'function') {
            window.updateGraphTheme(currentlyLight);
        }
    });
}

/**
 * LLM Switching functionality
 */
async function setupLLM() {
    const selector = document.getElementById('llm-selector');
    if (!selector) return;
    const rate = document.getElementById('selected-model-rate');

    async function showModelRate() {
        const selected = selector.value;
        rate.title = '';
        if (!selected) {
            rate.textContent = '';
            return;
        }
        rate.textContent = 'Loading pricing...';
        try {
            const catalog = await loadModelCatalog();
            if (selector.value !== selected) return;
            const model = catalog.models.find(entry => entry.id === selected);
            rate.textContent = model?.rates[0] ?? 'Pricing unavailable in the OpenAI catalog';
            if (model?.rates.length) {
                rate.title = [`Standard USD rates as of ${catalog.as_of}`, ...model.rates].join('\n');
            }
        } catch {
            if (selector.value === selected) rate.textContent = 'Could not load pricing';
        }
    }

    let currentModel = selector.value;
    try {
        const response = await fetch('/api/llm');
        if (response.ok) {
            const data = await response.json();

            currentModel = data.current_llm;
            selector.replaceChildren(...data.available_llms.map(model => {
                // Prettify name if it's a common one, otherwise use as-is
                let label = model;
                if (model === 'gemini-2.0-flash-exp') label = 'Gemini 2.0 Flash';
                if (model === 'gemini-3.5-flash') label = 'Gemini 3.5 Flash';
                if (model === 'gpt-4o-2024-05-13') label = 'GPT-4o';

                return new Option(label, model, false, model === currentModel);
            }));
        }
    } catch (e) {
        console.error('Error fetching LLM status:', e);
    }
    showModelRate();

    // Handle change
    selector.addEventListener('change', async () => {
        const newLLM = selector.value;
        selector.disabled = true;
        showModelRate();

        try {
            const response = await fetch('/api/llm', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ llm_name: newLLM })
            });

            if (response.ok) {
                const data = await response.json();
                currentModel = data.current_llm;
                if (selector.value !== currentModel) {
                    selector.value = currentModel;
                    showModelRate();
                }
                console.log(`LLM switched to ${data.current_llm}`);
                addChatMessage(`🔄 Switched to **${newLLM}** model.`, 'system');
            } else {
                throw new Error('Failed to update LLM');
            }
        } catch (e) {
            selector.value = currentModel;
            showModelRate();
            console.error('Error updating LLM:', e);
            addChatMessage(`❌ Error switching LLM: ${e.message}`, 'system');
        } finally {
            selector.disabled = false;
        }
    });
}

function setupModelCatalog() {
    const dialog = document.getElementById('model-catalog');
    const search = document.getElementById('model-catalog-search');
    const status = document.getElementById('model-catalog-status');
    const rows = document.getElementById('model-catalog-rows');
    let catalog;

    function render() {
        const query = search.value.trim().toLowerCase();
        const matches = catalog.models.filter(model =>
            [model.id, model.group, model.status].join(' ').toLowerCase().includes(query)
        );
        rows.replaceChildren(...matches.map(model => {
            const row = document.createElement('tr');
            const link = document.createElement('a');
            link.href = 'https://developers.openai.com' + (model.path || `/api/docs/models/${encodeURIComponent(model.id)}`);
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            link.textContent = model.id;
            row.insertCell().append(link);
            row.insertCell().textContent = model.status ? `${model.group} / ${model.status}` : model.group;
            row.insertCell().textContent = model.rates.join('\n') ||
                (model.status === 'Shut down' || model.group === 'Open-weight models'
                    ? 'Not applicable' : 'See model documentation');
            return row;
        }));
        status.textContent = `${matches.length} of ${catalog.models.length} models`;
    }

    search.addEventListener('input', () => { if (catalog) render(); });
    document.getElementById('open-model-catalog').addEventListener('click', async () => {
        dialog.showModal();
        if (catalog) return;
        status.textContent = 'Loading model catalog...';
        try {
            catalog = await loadModelCatalog();
            document.getElementById('model-catalog-date').textContent = `Pricing snapshot: ${catalog.as_of}`;
            render();
        } catch (error) {
            catalog = undefined;
            status.textContent = 'Could not load the model catalog. See OpenAI pricing above.';
            console.error('Error loading OpenAI model catalog:', error);
        }
    });
}

/**
 * Splitter resize functionality
 */
function setupSplitters() {
    const leftPanel = document.getElementById('left-panel');
    const rightPanel = document.getElementById('right-panel');
    const leftSplitter = document.getElementById('left-splitter');
    const rightSplitter = document.getElementById('right-splitter');

    let isResizing = false;
    let currentSplitter = null;

    function startResize(e, splitter) {
        isResizing = true;
        currentSplitter = splitter;
        document.body.classList.add('resizing');
        splitter.classList.add('dragging');
        e.preventDefault();
    }

    function doResize(e) {
        if (!isResizing) return;

        const containerRect = document.querySelector('.main-content').getBoundingClientRect();

        if (currentSplitter === leftSplitter) {
            // Resize left panel
            let newWidth = e.clientX - containerRect.left;
            newWidth = Math.max(180, Math.min(500, newWidth));
            leftPanel.style.width = newWidth + 'px';
        } else if (currentSplitter === rightSplitter) {
            // Resize right panel
            let newWidth = containerRect.right - e.clientX;
            newWidth = Math.max(200, Math.min(500, newWidth));
            rightPanel.style.width = newWidth + 'px';
        }

        // Trigger GoJS diagram resize
        if (typeof myDiagram !== 'undefined' && myDiagram) {
            myDiagram.requestUpdate();
        }
    }

    function stopResize() {
        if (isResizing) {
            isResizing = false;
            document.body.classList.remove('resizing');
            if (currentSplitter) {
                currentSplitter.classList.remove('dragging');
            }
            currentSplitter = null;
        }
    }

    // Event listeners
    leftSplitter.addEventListener('mousedown', (e) => startResize(e, leftSplitter));
    rightSplitter.addEventListener('mousedown', (e) => startResize(e, rightSplitter));
    document.addEventListener('mousemove', doResize);
    document.addEventListener('mouseup', stopResize);
}

/**
 * Tab switching functionality
 */
function setupTabs() {
    const tabBtns = document.querySelectorAll('.tab-btn');
    const tabContents = document.querySelectorAll('.tab-content');

    tabBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            const tabId = btn.dataset.tab;

            // Update buttons
            tabBtns.forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            // Update content
            tabContents.forEach(content => {
                content.classList.remove('active');
                if (content.id === `${tabId}-tab`) {
                    content.classList.add('active');
                }
            });

            syncVizAvailability(tabId);
        });
    });

    const activeTab = document.querySelector('.tab-btn.active');
    syncVizAvailability(activeTab ? activeTab.dataset.tab : 'source');
}

function syncVizAvailability(activeTabId) {
    const sourceOntologyActive = activeTabId === 'source';
    const tabBtns = document.querySelectorAll('.viz-tab-btn');

    tabBtns.forEach(btn => {
        const disabled = sourceOntologyActive && btn.dataset.viz !== 'graph';
        btn.disabled = disabled;
        btn.classList.toggle('disabled', disabled);
        btn.title = disabled
            ? 'Source Ontology uses Ontology View only'
            : btn.dataset.viz === 'graph'
                ? 'Ontology View'
                : '';
    });

    if (sourceOntologyActive) {
        currentVizMode = 'graph';
        tabBtns.forEach(btn => btn.classList.toggle('active', btn.dataset.viz === 'graph'));
        if (currentClassName) {
            loadGraphData(currentClassName);
        }
    }
}

/**
 * Source ontology discovery and extraction powered by Onto2AI MCP.
 */
function setupSourceOntology() {
    const searchInput = document.getElementById('source-search-input');
    const searchBtn = document.getElementById('source-search-btn');
    const extractBtn = document.getElementById('source-extract-btn');

    if (!searchInput || !searchBtn || !extractBtn) return;

    const runSearch = async () => {
        const query = searchInput.value.trim();
        if (!query) return;

        const resultsContainer = document.getElementById('source-results');
        const countBadge = document.getElementById('source-results-count');
        const status = document.getElementById('source-status');
        resultsContainer.innerHTML = '<div class="loading">Searching source ontology...</div>';
        if (status) status.textContent = '';

        try {
            const params = new URLSearchParams({ q: query, limit: '25' });
            const response = await fetch(`/api/source/search?${params.toString()}`);
            const data = await response.json();
            if (!response.ok) {
                throw new Error(typeof data.detail === 'string' ? data.detail : 'Source search failed');
            }

            const rows = Array.isArray(data) ? data : [];
            if (countBadge) countBadge.textContent = rows.length;
            if (rows.length === 0) {
                resultsContainer.innerHTML = '<div class="placeholder">No source ontology concepts matched</div>';
                return;
            }

            resultsContainer.innerHTML = rows.map((item, index) => `
                <div class="source-result-item" data-label="${escapeHtml(item.label)}" data-uri="${escapeHtml(item.uri || '')}" style="animation-delay: ${index * 20}ms">
                    <div class="source-result-main">
                        <span class="source-kind">${escapeHtml(item.kind || 'resource')}</span>
                        <span class="source-label">${escapeHtml(item.label)}</span>
                    </div>
                    <div class="source-definition">${escapeHtml(item.definition || 'No definition available')}</div>
                    <div class="source-meta">
                        <span>${escapeHtml(item.match_reason || 'matched source ontology')}</span>
                        <span>score ${escapeHtml(item.score)}</span>
                    </div>
                    <div class="source-actions">
                        <button class="mini-btn source-preview-btn" data-label="${escapeHtml(item.label)}">Preview</button>
                        <button class="mini-btn source-add-btn" data-label="${escapeHtml(item.label)}">Add</button>
                    </div>
                </div>
            `).join('');
        } catch (error) {
            console.error('Source search error:', error);
            resultsContainer.innerHTML = `<div class="placeholder danger-text">${escapeHtml(error.message)}</div>`;
        }
    };

    searchBtn.addEventListener('click', runSearch);
    searchInput.addEventListener('keypress', (event) => {
        if (event.key === 'Enter') runSearch();
    });

    document.getElementById('source-results').addEventListener('click', async (event) => {
        const previewBtn = event.target.closest('.source-preview-btn');
        const addBtn = event.target.closest('.source-add-btn');
        if (previewBtn) {
            await previewSourceConcept(previewBtn.dataset.label);
        }
        if (addBtn) {
            addSourceSeed(addBtn.dataset.label);
        }
    });

    document.getElementById('source-seeds').addEventListener('click', (event) => {
        const removeBtn = event.target.closest('.source-seed-remove');
        if (!removeBtn) return;
        sourceExtractionSeeds = sourceExtractionSeeds.filter(label => label !== removeBtn.dataset.label);
        renderSourceSeeds();
    });

    extractBtn.addEventListener('click', extractSourceSeeds);
}

function addSourceSeed(label) {
    if (!label || sourceExtractionSeeds.includes(label)) return;
    sourceExtractionSeeds.push(label);
    renderSourceSeeds();
}

function renderSourceSeeds() {
    const seedsContainer = document.getElementById('source-seeds');
    const countBadge = document.getElementById('source-seeds-count');
    if (countBadge) countBadge.textContent = sourceExtractionSeeds.length;

    if (sourceExtractionSeeds.length === 0) {
        seedsContainer.innerHTML = '<div class="placeholder">Preview or add source classes to build a workspace subset</div>';
        return;
    }

    seedsContainer.innerHTML = sourceExtractionSeeds.map(label => `
        <div class="source-seed">
            <span>${escapeHtml(label)}</span>
            <button class="source-seed-remove" data-label="${escapeHtml(label)}" title="Remove seed">×</button>
        </div>
    `).join('');
}

async function previewSourceConcept(label) {
    const propertiesContent = document.getElementById('properties-content');
    propertiesContent.innerHTML = '<div class="loading">Previewing source concept...</div>';
    addSourceSeed(label);

    try {
        const params = new URLSearchParams({ class_name: label, include_incoming: 'true' });
        const response = await fetch(`/api/source/preview?${params.toString()}`);
        const data = await response.json();
        if (!response.ok) {
            throw new Error(typeof data.detail === 'string' ? data.detail : 'Preview failed');
        }

        renderSourcePreview(data, propertiesContent);
        renderSourcePreviewGraph(data);
    } catch (error) {
        console.error('Source preview error:', error);
        propertiesContent.innerHTML = `<div class="placeholder danger-text">${escapeHtml(error.message)}</div>`;
    }
}

function renderSourcePreview(data, container) {
    const classes = Array.isArray(data.classes) ? data.classes : [];
    const selected = classes.find(cls => cls.label === data.class_name || cls.uri === data.class_name)
        || classes[0];
    if (!selected) {
        container.innerHTML = '<div class="placeholder">No source class details found</div>';
        return;
    }
    showNodeProperties(sourceClassToGraphNode(selected, data.class_name));
}

function sourceClassToGraphNode(cls, selectedClass) {
    const properties = {
        sourceDocuments: cls.source_documents || [],
        definedIn: cls.defined_in || [],
        extendedBy: cls.extended_by || []
    };
    for (const property of Array.isArray(cls.properties) ? cls.properties : []) {
        const name = property.name || property.uri || 'Property';
        const details = [
            property.type || 'Resource',
            property.cardinality ? `cardinality ${property.cardinality}` : null,
            property.requirement || null,
            property.unique ? 'unique' : null,
            property.definition || null
        ].filter(Boolean);
        properties[name] = details.join(' · ');
    }

    return {
        key: cls.uri || cls.label,
        label: cls.label || 'Class',
        uri: cls.uri || '',
        definition: cls.definition || '',
        category: 'class',
        properties,
        sourceOntology: true,
        isCenter: cls.label === selectedClass || cls.uri === selectedClass
    };
}

async function showSourceNodeProperties(nodeData) {
    const propertiesContent = document.getElementById('properties-content');
    const identifier = nodeData.uri || nodeData.label;
    propertiesContent.innerHTML = `<div class="loading">Loading ${escapeHtml(nodeData.label)} properties...</div>`;

    try {
        const params = new URLSearchParams({ class_name: identifier, include_incoming: 'true' });
        const response = await fetch(`/api/source/preview?${params.toString()}`);
        const data = await response.json();
        if (!response.ok || data.status === 'error' || data.error) {
            throw new Error(data.error || (typeof data.detail === 'string' ? data.detail : 'Source class preview failed'));
        }
        renderSourcePreview(data, propertiesContent);
    } catch (error) {
        console.error('Source node property error:', error);
        propertiesContent.innerHTML = `<div class="placeholder danger-text">${escapeHtml(error.message)}</div>`;
    }
}

window.showSourceNodeProperties = showSourceNodeProperties;

function renderSourcePreviewGraph(data) {
    const relationships = Array.isArray(data.relationships) ? data.relationships : [];
    const nodeMap = new Map();
    for (const cls of Array.isArray(data.classes) ? data.classes : []) {
        const node = sourceClassToGraphNode(cls, data.class_name);
        nodeMap.set(node.key, node);
    }
    relationships.forEach(rel => {
        const sourceKey = rel.source_uri || rel.source_class;
        const targetKey = rel.target_uri || rel.target_class;
        if (rel.source_class && !nodeMap.has(sourceKey)) {
            nodeMap.set(sourceKey, {
                key: sourceKey,
                label: rel.source_class,
                uri: rel.source_uri || '',
                category: 'class',
                properties: {},
                sourceOntology: true
            });
        }
        if (rel.target_class && !nodeMap.has(targetKey)) {
            nodeMap.set(targetKey, {
                key: targetKey,
                label: rel.target_class,
                uri: rel.target_uri || '',
                category: 'class',
                properties: {},
                sourceOntology: true
            });
        }
    });

    const graphData = {
        nodes: Array.from(nodeMap.values()),
        links: relationships
            .filter(rel => rel.source_class && rel.target_class && rel.relationship_type)
            .map(rel => ({
                from: rel.source_uri || rel.source_class,
                to: rel.target_uri || rel.target_class,
                relationship: rel.relationship_type,
                relationshipLabel: rel.relationship_label || rel.relationship_type,
                uri: rel.relationship_uri || '',
                definition: rel.definition || '',
                cardinality: rel.cardinality || '',
                requirement: rel.requirement || '',
                properties: {
                    cardinality: rel.cardinality || '',
                    requirement: rel.requirement || '',
                    unique: !!rel.unique,
                    sourceDocuments: rel.source_documents || [],
                    definedIn: rel.defined_in || [],
                    extendedBy: rel.extended_by || []
                }
            })),
        query: 'Onto2AI MCP preview_concept_neighborhood'
    };

    if (graphData.nodes.length > 0 && typeof loadGraphFromData === 'function') {
        loadGraphFromData(graphData);
    }
}

async function extractSourceSeeds() {
    const status = document.getElementById('source-status');
    if (sourceExtractionSeeds.length === 0) {
        status.textContent = 'Add at least one source class before extracting.';
        status.className = 'source-status warning-text';
        return;
    }

    status.textContent = 'Extracting source subset into workspace...';
    status.className = 'source-status';

    try {
        const response = await fetch('/api/source/extract', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                class_names: sourceExtractionSeeds,
                flatten_inheritance: document.getElementById('source-flatten-inheritance').checked
            })
        });
        const data = await response.json();
        if (!response.ok) {
            throw new Error(typeof data.detail === 'string' ? data.detail : 'Extraction failed');
        }

        status.textContent = `Extracted ${escapeHtml(data.class_count || sourceExtractionSeeds.length)} class(es) into workspace.`;
        status.className = 'source-status success-text';
        await Promise.all([
            loadClasses(),
            loadRelationships(),
            loadIndividuals(),
            loadDatatypes(),
            loadClassHierarchy()
        ]);
    } catch (error) {
        console.error('Source extraction error:', error);
        status.textContent = error.message;
        status.className = 'source-status danger-text';
    }
}

/**
 * Load and display class list
 */
async function loadClasses() {
    const listContainer = document.getElementById('class-list');
    const countBadge = document.getElementById('classes-count');

    try {
        const response = await fetch('/api/classes');
        if (!response.ok) throw new Error('Failed to load classes');

        const classes = await response.json();
        if (countBadge) countBadge.textContent = classes.length;

        listContainer.innerHTML = classes.map((cls, index) => `
            <div class="class-item"
                 data-label="${escapeHtml(cls.label)}"
                 style="animation-delay: ${index * 30}ms">
                <span class="class-icon">◆</span>
                ${escapeHtml(cls.label)}
            </div>
        `).join('');

        // Use event delegation for class item clicks
        listContainer.addEventListener('click', (event) => {
            const item = event.target.closest('.class-item');
            if (item) {
                // Update active state across both lists
                document.querySelectorAll('.class-item, .rel-item').forEach(i => i.classList.remove('active'));
                item.classList.add('active');

                currentClassName = item.dataset.label;

                // Load based on current viz mode
                if (currentVizMode === 'graph') {
                    loadGraphData(currentClassName);
                } else {
                    loadUmlData(currentClassName, currentVizMode);
                }
            }
        });

    } catch (error) {
        console.error('Error loading classes:', error);
        listContainer.innerHTML = '<div class="placeholder">Failed to load classes. Is the server running?</div>';
    }
}

/**
 * Load and display relationship list
 */
async function loadRelationships() {
    const listContainer = document.getElementById('relationship-list');
    const countBadge = document.getElementById('relationships-count');

    try {
        const response = await fetch('/api/relationships');
        if (!response.ok) throw new Error('Failed to load relationships');

        const rels = await response.json();
        if (countBadge) countBadge.textContent = rels.length;

        listContainer.innerHTML = rels.map((rel, index) => `
            <div class="rel-item"
                 data-source="${escapeHtml(rel.source_class)}"
                 data-type="${escapeHtml(rel.relationship_type)}"
                 data-target="${escapeHtml(rel.target_class)}"
                 style="animation-delay: ${index * 20}ms">
                <span class="rel-source">${escapeHtml(rel.source_class)}</span>
                <span class="rel-arrow">→</span>
                <span class="rel-type">${escapeHtml(rel.relationship_label || rel.relationship_type)}</span>
                <span class="rel-arrow">→</span>
                <span class="rel-target">${escapeHtml(rel.target_class)}</span>
                ${rel.requirement === 'Mandatory' ? '<span class="rel-badge mandatory">req</span>' : ''}
            </div>
        `).join('');

        // Click handler: focus on the source class
        listContainer.addEventListener('click', (event) => {
            const item = event.target.closest('.rel-item');
            if (item) {
                document.querySelectorAll('.class-item, .rel-item').forEach(i => i.classList.remove('active'));
                item.classList.add('active');

                currentClassName = item.dataset.source;

                if (currentVizMode === 'graph') {
                    loadGraphData(currentClassName);
                } else {
                    loadUmlData(currentClassName, currentVizMode);
                }
            }
        });

    } catch (error) {
        console.error('Error loading relationships:', error);
        listContainer.innerHTML = '<div class="placeholder">Failed to load relationships.</div>';
    }
}

/**
 * Setup collapsible staging sections
 */
function setupStagingSections() {
    document.querySelectorAll('.staging-section-header').forEach(header => {
        header.addEventListener('click', () => {
            const body = header.nextElementSibling;
            const toggle = header.querySelector('.section-toggle');
            const isCollapsed = body.classList.toggle('collapsed');
            toggle.textContent = isCollapsed ? '▶' : '▼';
        });
    });
}

/**
 * Load and display named individuals grouped by rdf:type
 */
async function loadIndividuals() {
    const listContainer = document.getElementById('individual-list');
    const countBadge = document.getElementById('individuals-count');

    try {
        const response = await fetch('/api/individuals');
        if (!response.ok) throw new Error('Failed to load individuals');

        const groups = await response.json();
        const totalCount = groups.reduce((sum, g) => sum + g.count, 0);
        if (countBadge) countBadge.textContent = totalCount;

        if (groups.length === 0) {
            listContainer.innerHTML = '<div class="placeholder">No named individuals found</div>';
            return;
        }

        listContainer.innerHTML = groups.map(group => `
            <div class="individual-group">
                <div class="individual-group-header" data-type="${escapeHtml(group.type_label)}">
                    <span class="group-toggle">▼</span>
                    <span class="group-type-label">${escapeHtml(group.type_label)}</span>
                    <span class="group-count">${group.count}</span>
                </div>
                <div class="individual-group-body">
                    ${group.members.map(m => `
                        <div class="individual-item" data-label="${escapeHtml(m.label)}" data-type="${escapeHtml(group.type_label)}" title="${escapeHtml(m.definition || '')}">
                            <span class="individual-icon">●</span>
                            ${escapeHtml(m.label)}
                        </div>
                    `).join('')}
                </div>
            </div>
        `).join('');

        // Toggle group collapse
        listContainer.querySelectorAll('.individual-group-header').forEach(header => {
            header.addEventListener('click', (e) => {
                e.stopPropagation();
                const body = header.nextElementSibling;
                const toggle = header.querySelector('.group-toggle');
                const isCollapsed = body.classList.toggle('collapsed');
                toggle.textContent = isCollapsed ? '▶' : '▼';
            });
        });

        // Click handler: clicking an individual focuses graph on its type class
        listContainer.addEventListener('click', (event) => {
            const item = event.target.closest('.individual-item');
            if (item) {
                document.querySelectorAll('.class-item, .rel-item, .individual-item').forEach(i => i.classList.remove('active'));
                item.classList.add('active');

                currentClassName = item.dataset.type;
                if (currentVizMode === 'graph') {
                    loadGraphData(currentClassName);
                } else {
                    loadUmlData(currentClassName, currentVizMode);
                }
            }
        });

    } catch (error) {
        console.error('Error loading individuals:', error);
        listContainer.innerHTML = '<div class="placeholder">Failed to load individuals.</div>';
    }
}

/**
 * Load and display datatypes
 */
async function loadDatatypes() {
    const listContainer = document.getElementById('datatype-list');
    const countBadge = document.getElementById('datatypes-count');

    try {
        const response = await fetch('/api/datatypes');
        if (!response.ok) throw new Error('Failed to load datatypes');

        const datatypes = await response.json();
        if (countBadge) countBadge.textContent = datatypes.length;

        if (datatypes.length === 0) {
            listContainer.innerHTML = '<div class="placeholder">No datatypes staged</div>';
            return;
        }

        listContainer.innerHTML = datatypes.map((dt, index) => `
            <div class="datatype-item" data-label="${escapeHtml(dt.label)}" title="${escapeHtml(dt.definition || dt.uri || '')}" style="animation-delay: ${index * 30}ms">
                <span class="datatype-icon">◇</span>
                ${escapeHtml(dt.label)}
            </div>
        `).join('');

    } catch (error) {
        console.error('Error loading datatypes:', error);
        listContainer.innerHTML = '<div class="placeholder">Failed to load datatypes.</div>';
    }
}

/**
 * Load and display class hierarchy tree
 */
async function loadClassHierarchy() {
    const listContainer = document.getElementById('hierarchy-list');
    const countBadge = document.getElementById('hierarchy-count');

    try {
        const response = await fetch('/api/class-hierarchy');
        if (!response.ok) throw new Error('Failed to load class hierarchy');

        const data = await response.json();
        if (countBadge) countBadge.textContent = data.total_edges;

        if (!data.tree || data.tree.length === 0) {
            listContainer.innerHTML = '<div class="placeholder">No class hierarchy found</div>';
            return;
        }

        function renderNode(node, depth) {
            const hasChildren = node.children && node.children.length > 0;
            const indent = depth * 16;
            const icon = hasChildren ? '▼' : '•';
            const iconClass = hasChildren ? 'hierarchy-toggle' : 'hierarchy-leaf';

            let html = `
                <div class="hierarchy-node" data-label="${escapeHtml(node.label)}" data-depth="${depth}" title="${escapeHtml(node.definition || '')}">
                    <div class="hierarchy-node-row" style="padding-left: ${indent}px">
                        <span class="${iconClass}">${icon}</span>
                        <span class="hierarchy-label">${escapeHtml(node.label)}</span>
                    </div>`;

            if (hasChildren) {
                html += `<div class="hierarchy-children">`;
                for (const child of node.children) {
                    html += renderNode(child, depth + 1);
                }
                html += `</div>`;
            }

            html += `</div>`;
            return html;
        }

        listContainer.innerHTML = data.tree.map(root => renderNode(root, 0)).join('');

        // Toggle collapse for parent nodes
        listContainer.querySelectorAll('.hierarchy-toggle').forEach(toggle => {
            toggle.addEventListener('click', (e) => {
                e.stopPropagation();
                const node = toggle.closest('.hierarchy-node');
                const children = node.querySelector('.hierarchy-children');
                if (children) {
                    const isCollapsed = children.classList.toggle('collapsed');
                    toggle.textContent = isCollapsed ? '▶' : '▼';
                }
            });
        });

        // Click handler: clicking a hierarchy node focuses graph on that class
        listContainer.addEventListener('click', (event) => {
            const row = event.target.closest('.hierarchy-node-row');
            if (row && !event.target.classList.contains('hierarchy-toggle')) {
                const node = row.closest('.hierarchy-node');
                const label = node.dataset.label;

                document.querySelectorAll('.class-item, .rel-item, .individual-item, .hierarchy-node-row').forEach(i => i.classList.remove('active'));
                row.classList.add('active');

                currentClassName = label;
                if (currentVizMode === 'graph') {
                    loadGraphData(currentClassName);
                } else {
                    loadUmlData(currentClassName, currentVizMode);
                }
            }
        });

    } catch (error) {
        console.error('Error loading class hierarchy:', error);
        listContainer.innerHTML = '<div class="placeholder">Failed to load hierarchy.</div>';
    }
}

/**
 * Visualization Tab switching logic (Graph vs UML vs Pydantic)
 */
function setupVizTabs() {
    const tabBtns = document.querySelectorAll('.viz-tab-btn');

    tabBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.disabled) return;

            const mode = btn.dataset.viz;
            if (mode === currentVizMode) return;

            // Update UI
            tabBtns.forEach(b => b.classList.remove('active'));
            btn.classList.add('active');

            currentVizMode = mode;

            // Refresh visualization if a class is currently selected
            if (currentClassName) {
                if (currentVizMode === 'graph') {
                    loadGraphData(currentClassName);
                } else {
                    loadUmlData(currentClassName, currentVizMode);
                }
            }
        });
    });
}

/**
 * Search functionality
 */
function setupSearch() {
    // Class filter
    const searchInput = document.getElementById('search-input');
    searchInput.addEventListener('input', (e) => {
        const query = e.target.value.toLowerCase();
        const items = document.querySelectorAll('.class-item');
        items.forEach(item => {
            const label = item.dataset.label.toLowerCase();
            item.style.display = label.includes(query) ? 'flex' : 'none';
        });
    });

    // Relationship filter
    const relSearchInput = document.getElementById('rel-search-input');
    if (relSearchInput) {
        relSearchInput.addEventListener('input', (e) => {
            const query = e.target.value.toLowerCase();
            const items = document.querySelectorAll('.rel-item');
            items.forEach(item => {
                const source = (item.dataset.source || '').toLowerCase();
                const type = (item.dataset.type || '').toLowerCase();
                const target = (item.dataset.target || '').toLowerCase();
                const match = source.includes(query) || type.includes(query) || target.includes(query);
                item.style.display = match ? 'flex' : 'none';
            });
        });
    }
}

/**
 * Chat functionality
 */
function setupChat() {
    const chatInput = document.getElementById('chat-input');
    const sendBtn = document.getElementById('chat-send');
    const messagesContainer = document.getElementById('chat-messages');

    const sendMessage = async () => {
        const message = chatInput.value.trim();
        if (!message) return;

        // Add user message
        addChatMessage(message, 'user');
        chatInput.value = '';

        // Show loading
        const loadingId = addChatMessage('Thinking...', 'assistant');

        try {
            const response = await fetch('/api/chat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message })
            });

            const data = await response.json().catch(() => ({}));

            if (!response.ok) {
                const detail = typeof data.detail === 'string'
                    ? data.detail
                    : data.detail?.message || 'Chat request failed';
                throw new Error(detail);
            }

            // Replace loading with response
            const loadingEl = document.getElementById(loadingId);
            if (loadingEl) {
                const contentEl = loadingEl.querySelector('.message-content');
                let responseContent = data.response || 'The model did not return a response.';
                if (Array.isArray(data.suggestions) && data.suggestions.length > 0) {
                    responseContent += '\n\nSuggested checks:\n' + data.suggestions.map(item => `- ${item}`).join('\n');
                }
                contentEl.innerHTML = formatMessageContent(responseContent, 'assistant');

                // Re-apply syntax highlighting to any new code blocks
                if (typeof hljs !== 'undefined') {
                    contentEl.querySelectorAll('pre code').forEach((block) => {
                        hljs.highlightElement(block);
                    });
                }
            }

            // Check if response includes graph data and display it
            if (data.graph_data && data.graph_data.nodes && data.graph_data.nodes.length > 0) {
                loadGraphFromData(data.graph_data);

                // Add a note that graph was displayed
                addChatMessage('📊 Graph visualization updated in the center panel.', 'system');
            }

        } catch (error) {
            console.error('Chat error:', error);
            const loadingEl = document.getElementById(loadingId);
            if (loadingEl) {
                loadingEl.querySelector('.message-content').textContent = error.message;
            }
        }
    };

    sendBtn.addEventListener('click', sendMessage);
    chatInput.addEventListener('keypress', (e) => {
        if (e.key === 'Enter') sendMessage();
    });
}

/**
 * Format message content based on role (Markdown/HTML for assistant)
 */
function formatMessageContent(content, role) {
    if (role === 'user') {
        return `<p>${escapeHtml(content)}</p>`;
    }

    if (role === 'system') {
        return content;
    }

    // Role is assistant - try HTML or Markdown
    const hasHtmlTags = /<[a-z][\s\S]*>/i.test(content);

    if (hasHtmlTags) {
        return content; // Direct HTML
    }

    try {
        const m = typeof marked === 'object' && marked.marked ? marked.marked : marked;
        if (typeof m === 'object' && typeof m.parse === 'function') {
            return m.parse(content);
        } else if (typeof m === 'function') {
            return m(content);
        }
    } catch (e) {
        console.error('Markdown parsing error:', e);
    }

    return content.replace(/\n/g, '<br>');
}

/**
 * Add a chat message to the container
 */
function addChatMessage(content, role) {
    const container = document.getElementById('chat-messages');
    const id = `msg-${Date.now()}`;

    const formattedContent = formatMessageContent(content, role);

    const msgHtml = `
        <div class="chat-message ${role}" id="${id}">
            <div class="message-content">${formattedContent}</div>
        </div>
    `;

    container.insertAdjacentHTML('beforeend', msgHtml);
    container.scrollTop = container.scrollHeight;

    // Apply highlighting to code blocks if highlight.js is present
    if (role === 'assistant' && typeof hljs !== 'undefined') {
        const msgEl = document.getElementById(id);
        msgEl.querySelectorAll('pre code').forEach((block) => {
            hljs.highlightElement(block);
        });
    }

    return id;
}

// Configure marked.js for custom highlighting and styling
function configureMarked() {
    const m = typeof marked === 'object' && marked.marked ? marked.marked : marked;
    if (typeof m === 'object' && typeof m.setOptions === 'function') {
        m.setOptions({
            highlight: function (code, lang) {
                if (typeof hljs !== 'undefined') {
                    if (lang && hljs.getLanguage(lang)) {
                        return hljs.highlight(code, { language: lang }).value;
                    }
                    return hljs.highlightAuto(code).value;
                }
                return code;
            },
            breaks: true,
            gfm: true
        });
    }
}
configureMarked();


/**
 * Cypher query functionality
 */
function setupQuery() {
    const runBtn = document.getElementById('run-query');
    const queryInput = document.getElementById('cypher-input');
    const resultsContainer = document.getElementById('query-results');
    const propertiesContent = document.getElementById('properties-content');

    runBtn.addEventListener('click', async () => {
        const query = queryInput.value.trim();
        if (!query) return;

        resultsContainer.innerHTML = '<div class="loading">Running query...</div>';

        try {
            const response = await fetch('/api/cypher', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ query })
            });

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.detail || 'Query failed');
            }

            // Check result type
            if (data.result_type === 'graph' && data.graph_data && data.graph_data.nodes.length > 0) {
                // Display graph in middle panel
                loadGraphFromData(data.graph_data);

                resultsContainer.innerHTML = `
                    <div style="margin-bottom: 8px; color: var(--success);">
                        📊 Graph displayed in center panel (${data.graph_data.nodes.length} nodes, ${data.graph_data.links.length} links)
                    </div>
                    <div style="color: var(--text-muted); font-size: 0.8rem;">
                        ${data.count} result row(s)
                    </div>
                `;
            } else {
                // Display table in right panel
                if (data.results.length > 0 && data.table_columns) {
                    displayTableResults(data.results, data.table_columns, propertiesContent);

                    resultsContainer.innerHTML = `
                        <div style="margin-bottom: 8px; color: var(--success);">
                            📋 Table displayed in Properties panel
                        </div>
                        <div style="color: var(--text-muted); font-size: 0.8rem;">
                            ${data.count} result row(s), ${data.table_columns.length} column(s)
                        </div>
                    `;
                } else {
                    resultsContainer.innerHTML = `
                        <div style="margin-bottom: 8px; color: var(--text-muted);">
                            ${data.count} result(s)
                        </div>
                        <pre>${escapeHtml(JSON.stringify(data.results, null, 2))}</pre>
                    `;
                }
            }

        } catch (error) {
            console.error('Query error:', error);
            resultsContainer.innerHTML = `
                <div style="color: var(--danger);">
                    Error: ${escapeHtml(error.message)}
                </div>
            `;
        }
    });
}

/**
 * Display tabular results in a panel
 */
function displayTableResults(results, columns, container) {
    if (!results || results.length === 0) {
        container.innerHTML = '<div class="placeholder">No results</div>';
        return;
    }

    // Build table HTML
    let tableHtml = `
        <div class="query-table-container">
            <table class="query-results-table">
                <thead>
                    <tr>
                        ${columns.map(col => `<th>${escapeHtml(col)}</th>`).join('')}
                    </tr>
                </thead>
                <tbody>
    `;

    for (const row of results) {
        tableHtml += '<tr>';
        for (const col of columns) {
            let value = row[col];
            if (value === null || value === undefined) {
                value = '-';
            } else if (typeof value === 'object') {
                value = JSON.stringify(value);
            }

            const strValue = String(value);
            const isHtml = /<[a-z][\s\S]*>/i.test(strValue);

            // Truncate long values if not HTML
            const displayValue = (!isHtml && strValue.length > 100)
                ? strValue.substring(0, 100) + '...'
                : strValue;

            if (isHtml) {
                tableHtml += `<td title="HTML Content">${displayValue}</td>`;
            } else {
                tableHtml += `<td title="${escapeHtml(strValue)}">${escapeHtml(displayValue)}</td>`;
            }
        }
        tableHtml += '</tr>';
    }

    tableHtml += `
                </tbody>
            </table>
        </div>
    `;

    container.innerHTML = tableHtml;
}

/**
 * Toolbar button handlers
 */
function setupToolbar() {
    document.getElementById('zoom-in').addEventListener('click', zoomIn);
    document.getElementById('zoom-out').addEventListener('click', zoomOut);
    document.getElementById('fit-view').addEventListener('click', fitView);
    document.getElementById('refresh-layout').addEventListener('click', refreshLayout);
    setupDesignFullscreen();
}

function setupDesignFullscreen() {
    const graphPanel = document.getElementById('graph-panel');
    const fullscreenBtn = document.getElementById('fullscreen-design');
    if (!graphPanel || !fullscreenBtn) return;

    function resizeDiagram() {
        if (typeof myDiagram !== 'undefined' && myDiagram) {
            myDiagram.requestUpdate();
            if (typeof centerDiagramContent === 'function') {
                centerDiagramContent();
            }
        }
    }

    function setFullscreen(enabled) {
        graphPanel.classList.toggle('fullscreen', enabled);
        fullscreenBtn.classList.toggle('active', enabled);
        fullscreenBtn.setAttribute('aria-pressed', String(enabled));
        fullscreenBtn.setAttribute('title', enabled ? 'Exit Full Screen' : 'Expand Design Window');
        fullscreenBtn.setAttribute('aria-label', enabled ? 'Exit Full Screen' : 'Expand Design Window');
        fullscreenBtn.textContent = enabled ? '×' : '⛶';
        setTimeout(resizeDiagram, 50);
        setTimeout(resizeDiagram, 250);
    }

    fullscreenBtn.addEventListener('click', () => {
        setFullscreen(!graphPanel.classList.contains('fullscreen'));
    });

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && graphPanel.classList.contains('fullscreen')) {
            setFullscreen(false);
        }
    });
}

/**
 * Helper: Escape HTML to prevent XSS
 */
function escapeHtml(unsafe) {
    if (!unsafe) return '';
    return String(unsafe)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}
