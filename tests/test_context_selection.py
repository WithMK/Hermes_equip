import tempfile
import unittest
from pathlib import Path

from hermes_equipment_poc.orchestrator import AgentOrchestraStateStore, SingleOrchestrator, OrchestratorRequest
from hermes_equipment_poc.orchestrator.context_selector import Selection, select, within
from test_single_orchestrator import FakeChat, FakeRag


def fixture():
    base = dict(file_name='manual.md', section='Service', source_type='document',
                text='## History\n' + 'Historical configuration. '*45 +
                '\n## E-024\n|pin|input|\n|---|---|\n|X12|vacuum|\n\n## Exceptions\nOnly if stopped.')
    return [dict(base, source_id='S1',record_id='a'), dict(base,source_id='S2',record_id='b'),
            dict(base,source_id='S3',record_id='c',text='Unrelated procedure.')]


class SelectionTests(unittest.TestCase):
    def test_default_enabled_and_cli_opt_out(self):
        from hermes_equipment_poc.orchestrator_cli import _parser
        self.assertTrue(Selection().enabled)
        args = ["--state-db", "unused.db", "--workspace-id", "W", "--equipment-rag-base-url", "http://localhost:1",
                "--context-manager-base-url", "http://localhost:2"]
        self.assertTrue(_parser().parse_args(args).context_selection)
        self.assertFalse(_parser().parse_args(args + ["--no-context-selection"]).context_selection)
        self.assertTrue(_parser().parse_args(args + ["--context-selection"]).context_selection)

    def pick(self, rows, kind='question', budget=30000):
        return select(rows,'E-024',kind,Selection(True),budget,lambda _:True)

    def test_extractive_exact_duplicate_rank_and_caution(self):
        rows = fixture()
        chosen = self.pick(rows)
        self.assertEqual([s['source_id'] for s in chosen], ['S1', 'S3'])
        self.assertEqual(chosen[0]['record_id'],'a')
        self.assertIn('History', rows[0]['text'])
        self.assertNotIn('History', chosen[0]['text'])
        self.assertIn('|X12|vacuum|',chosen[0]['text'])
        self.assertIn('Only if stopped.',chosen[0]['text'])
        self.assertEqual(chosen,self.pick(rows))
        rows[1]['exact_score']=2
        self.assertEqual(self.pick(rows)[0]['source_id'],'S2')

    def test_complex_code_pdf_and_semantic_hits(self):
        rows=fixture()
        rows[0].update(file_name='drawing.pdf',page=3)
        rows[1].update(source_type='code',code='void Reset() { if (ok) Clear(); }')
        out=self.pick(rows,'troubleshooting')
        self.assertEqual(len(out),3)
        self.assertEqual(out[0]['text'],rows[0]['text'])
        self.assertIn('page=3',out[0]['_selection_locator'])
        self.assertEqual(out[1]['code'],rows[1]['code'])
        self.assertEqual(self.pick(rows,budget=1),[])
        self.assertEqual(self.pick([]),[])
        self.assertIn('S3',[s['source_id'] for s in self.pick(list(reversed(rows)))])

    def test_complementary_semantic_source_without_identifier_is_preserved(self):
        rows = [dict(source_id='S1', source_type='document', text='E-024 vacuum alarm'),
                dict(source_id='S2', source_type='document', text='Interlock release requires the door sensor.')]
        self.assertEqual([s['source_id'] for s in self.pick(rows)], ['S1', 'S2'])

    def test_compression_retains_conditions_negation_and_cross_references(self):
        from hermes_equipment_poc.orchestrator.context_selector import excerpt
        for condition in ('If power is on, stop.', 'Never bypass the sensor.',
                          'When pressure drops, close the valve.', '전원을 끄지 않으면 작동 불가.'):
            source = dict(source_type='document', text='## E-024\nReset.\n## Limits\n'+condition+'\n## History\nLegacy.')
            self.assertIn(condition, excerpt(source, {'e-024'})['text'])
        for reference in ('See the following section.', 'Use [procedure][reset].'):
            source = dict(source_type='document', text='## E-024\n'+reference+'\n## Procedure\nDisconnect.\n[reset]: /manual')
            self.assertEqual(excerpt(source, {'e-024'}), source)

    def test_budget_exhaustion_is_not_reported_as_no_search_results(self):
        from hermes_equipment_poc.orchestrator import OrchestratorExecutionError
        for retrieval_mode, rows in [('required', fixture()), ('auto', [])]:
            with tempfile.TemporaryDirectory() as temp:
                store = AgentOrchestraStateStore(Path(temp)/'s.db')
                store.create_workspace('W', name='W')
                chat = FakeChat()
                engine = SingleOrchestrator(store, FakeRag(rows), chat,
                                            selection=Selection(max_chars=100))
                with self.assertRaisesRegex(OrchestratorExecutionError, 'ContextBudgetExceeded'):
                    engine.run(OrchestratorRequest('W', 'hello', task_id='budget', retrieval_mode=retrieval_mode))
                self.assertEqual(chat.calls, [])
                checkpoint = store.latest_checkpoint('budget')['payload']
                self.assertEqual(checkpoint['phase'], 'failed')
                self.assertEqual(checkpoint['context_metrics']['failure_type'], 'ContextBudgetExceeded')

    def test_limits_and_token_counter_reject_invalid_values(self):
        for value in (True, 1.5, '10', 0, -1):
            with self.assertRaises(ValueError):
                Selection(max_chars=value)
        for value in (True, -1, float('nan'), '2'):
            with self.assertRaises(ValueError):
                within([{'content':'a'}], Selection(), lambda _: value)

    def test_tokenizer_over_whole_messages(self):
        self.assertFalse(within([{'content':'abc'}],Selection(True,max_tokens=2),lambda ms:len(ms[0]['content'])))

    def test_same_request_real_prompt_ab(self):
        summaries=[]
        for enabled in (False,True):
            with tempfile.TemporaryDirectory() as temp:
                store=AgentOrchestraStateStore(Path(temp)/'state.db')
                store.create_workspace('W',name='Test')
                chat=FakeChat('확인 [S1]')
                result=SingleOrchestrator(store,FakeRag(fixture()),chat,selection=Selection(enabled)).run(
                    OrchestratorRequest('W','E-024',task_id='same'))
                m=store.latest_checkpoint('same')['payload']['context_metrics']
                self.assertEqual(result.answer,'확인 [S1]')
                self.assertEqual(len(m['calls']),1)
                self.assertEqual(m['calls'][0]['prompt_chars'],sum(len(x['content']) for x in chat.calls[0]['messages']))
                summaries.append((m['selected_count'],m['after_chars'],m['calls'][0]['prompt_chars']))
        self.assertEqual([x[0] for x in summaries],[3,2])
        self.assertLess(summaries[1][2],summaries[0][2])
        print('selection A/B: sources, evidence chars, prompt chars:',summaries)

    def test_specialist_receives_selected_only_and_rejects_excluded_citation(self):
        from hermes_equipment_poc.orchestrator import OpenAiSpecialistDispatcher, SpecialistAgent, OrchestratorExecutionError
        for answer,valid in [('매뉴얼 [S1]', True), ('매뉴얼 [S2]', False)]:
            with tempfile.TemporaryDirectory() as temp:
                store=AgentOrchestraStateStore(Path(temp)/'s.db')
                store.create_workspace('W',name='W')
                chat=FakeChat(answer)
                engine=SingleOrchestrator(store,FakeRag(fixture()),FakeChat(),selection=Selection(True),
                    specialists=OpenAiSpecialistDispatcher({SpecialistAgent.DOCUMENT:chat}))
                from hermes_equipment_poc.orchestrator import RequestKind
                req=OrchestratorRequest('W','E-024',request_kind=RequestKind.DOCUMENT_TASK)
                if valid:
                    result=engine.run(req)
                    calls=store.latest_checkpoint(result.task_id)['payload']['context_metrics']['calls']
                    self.assertEqual([x['role'] for x in calls],['document-agent'])
                else:
                    with self.assertRaises(OrchestratorExecutionError):
                        engine.run(req)
                self.assertNotIn('[S2]',chat.calls[0]['messages'][1]['content'])
