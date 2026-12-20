"""Start the single-user local A/O interface; no external bind option by design."""
from __future__ import annotations

import os
import copy
from pathlib import Path
from urllib.parse import urlsplit

from .http_client import JsonApiClient
from .orchestrator.context_selector import Selection
from .knowledge import EquipmentRagKnowledgeProvider
from .orchestrator import (AgentOrchestraStateStore, ContextManagerChatClient,
    MarkdownArtifactStore, SingleOrchestrator, SpecialistAgent, StateNotFoundError)
from .orchestrator_cli import _parser, _specialist_dispatcher
from .service_clients import EquipmentRagClient
from .agent_manager import AgentManager, ManagedDispatcher


def main(argv=None):
    parser = _parser()
    parser.description = 'Local A/O web interface (one process, http://127.0.0.1:8650)'
    parser.add_argument('--port', type=int, default=8650)
    parser.add_argument('--cm-interactive', action='store_true', help='Require idle ContextManager before submitting interactive work')
    parser.add_argument('--enable-document-uploads', action='store_true')
    parser.add_argument('--material-watch-config', type=Path, help='Operator-owned JSON list of project folders')
    parser.add_argument('--material-watch-interval', type=int, default=10)
    args = parser.parse_args(argv)
    if args.enable_document_uploads and len(os.environ.get('EQUIPMENT_RAG_INGESTION_KEY', '')) < 24:
        parser.error('EQUIPMENT_RAG_INGESTION_KEY must contain at least 24 characters')
    if args.material_watch_config and not args.enable_document_uploads:
        parser.error('--material-watch-config requires --enable-document-uploads')
    if not 1 <= args.material_watch_interval <= 3600:
        parser.error('--material-watch-interval must be 1..3600 seconds')
    from .material_watch import load_watch_config
    try:
        watch_entries = load_watch_config(args.material_watch_config)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if not 1 <= args.port <= 65535:
        parser.error('invalid port')
    if not args.workspace_root:
        parser.error('--workspace-root is required')
    root = Path(args.workspace_root).resolve(strict=True)
    store = AgentOrchestraStateStore(args.state_db)
    try:
        workspace = store.get_workspace(args.workspace_id)
        if workspace['domain_id'] != args.domain:
            parser.error('stored workspace domain differs from --domain')
        if Path(workspace['root_path']).resolve() != root:
            parser.error('stored workspace root differs from --workspace-root')
    except StateNotFoundError:
        store.create_workspace(args.workspace_id, name=args.workspace_name, root_path=str(root), domain_id=args.domain)
    artifacts = MarkdownArtifactStore(args.artifact_root) if args.artifact_root else None
    if artifacts and artifacts.root.is_relative_to(root):
        parser.error('artifact root must be outside workspace')
    def client(url, key, timeout=args.timeout_seconds):
        parsed = urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            parser.error('service URL must be HTTP(S), without credentials/query/fragment')
        return JsonApiClient(url, os.environ.get(key, ''), timeout, retry_count=0)
    rag = EquipmentRagClient(client(args.equipment_rag_base_url, 'EQUIPMENT_RAG_API_KEY'), retrieve_path=args.equipment_rag_retrieve_path)
    chat = ContextManagerChatClient(client(args.context_manager_base_url, 'CONTEXT_MANAGER_API_KEY'), args.context_model, chat_path=args.context_chat_path, session_field=args.context_session_field)
    entries, checks = [], {}
    for agent in SpecialistAgent:
        if args.domain == 'document' and agent is not SpecialistAgent.DOCUMENT:
            continue
        prefix = agent.value.replace('-', '_')
        url = getattr(args, prefix + '_base_url')
        probe = client(url, 'HERMES_' + prefix.upper() + '_API_KEY', 3.0)
        entries.append({'agent_id': agent.value, 'role': agent.value,
            'endpoint': url, 'enabled': args.enable_specialists,
            'model_route': 'Hermes profile → ContextManager → llama.cpp',
            'policy': 'Read-only profile expected; live tool permissions not verified',
            'health': 'not_checked'})
        if args.enable_specialists:
            checks[agent.value] = lambda c=probe: c.get('/v1/models')
    if Path(str(store.path) + '.web.db.worker.lock').exists():
        parser.error('worker lock exists; stop the previous server before changing Agent configuration')
    manager = AgentManager(str(store.path) + '.agents.db', args.workspace_id,
                           [{'role': e['role'], 'endpoint': e['endpoint']} for e in entries],
                           enabled=args.enable_specialists)
    provider_args = copy.copy(args)
    provider_args.enable_specialists = True
    configured = _specialist_dispatcher(provider_args)
    managed = ManagedDispatcher(manager, {role: provider for role, provider in configured.providers.items()
                                         if role.value in manager.templates}, args.domain)
    engine = SingleOrchestrator(store, chat=chat, selection=Selection(args.context_selection,args.context_max_sources,args.context_max_chars), knowledge_provider=EquipmentRagKnowledgeProvider(rag), domain_id=args.domain, specialists=managed if args.enable_specialists else None, artifact_store=artifacts)
    from .web_service import create_app
    import uvicorn
    uvicorn.run(create_app(engine, args.workspace_id, agents=entries, health_checks=checks,
                          cm_status=client(args.context_manager_base_url, 'CONTEXT_MANAGER_API_KEY', 8) if args.cm_interactive else None,
                          openai_api_key=os.environ.get('AO_API_KEY', ''),
                          agent_manager=manager, managed_dispatcher=managed,
                          material_client=client(args.equipment_rag_base_url, 'EQUIPMENT_RAG_INGESTION_KEY') if args.enable_document_uploads else None,
                          material_watch_entries=watch_entries, material_watch_interval=args.material_watch_interval,
                          retrieval_mode=args.retrieval_mode, candidate_limit=args.top_k),
                host='127.0.0.1', port=args.port, workers=1, proxy_headers=False)


if __name__ == '__main__':
    main()
