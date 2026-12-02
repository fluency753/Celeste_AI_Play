import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from calibration import cutscene_test
from orchestrator.game_session import ActError, parse_plan
from orchestrator.observation import describe_step
from orchestrator.workspace_files import tas


class TasParsingTests(unittest.TestCase):
    def test_digital_keys_and_simulation_mapping_preserve_independent_edges(self):
        self.assertEqual(tas.expand(['1,J','1,J,K','1','1,X,C']),['J','J,K','','X,C'])
        self.assertEqual(tas.to_sim(['1,J','1,J,K','1','1,X,C']),['1,J','1,J,K','1','1,X,T,Y'])
        for keys in ('S','Q','N','O','H'):
            with self.assertRaises(ValueError):tas.to_sim(['1,'+keys])
        # full game bindings for /sim and act windows: J also confirms, X also talks and cancels, C also cancels, N also talks
        self.assertEqual(tas.frames_to_sim(tas.expand(['1,J','1,J,K','1','1,X,C'])),['1,J,C','1,J,C,K','1','1,X,T,B,Y'])
        self.assertEqual(tas.frames_to_sim(tas.expand(['1,S,N','2,O','1,H'])),['1,P,N,T','2,C','1,G'])
        with self.assertRaises(ValueError):tas.frames_to_sim(tas.expand(['1,Q']))

    def test_a_button_bound_to_two_tas_keys_presses_on_the_same_frames_as_celestetas(self):
        # 4C 01: up dash (X also talks), then N (journal, also talks) at the lookout. CelesteTAS binds Talk to both
        # buttons, so N presses Talk while X is still held; the single T must be released on the frame before
        self.assertEqual(tas.frames_to_sim(tas.expand(['20,L,U,X','1,L,N','4,L'])),
                         ['19,L,U,X,T,B','1,L,U,X,B','1,L,N,T','4,L'])
        # cancel (X and C) and confirm (J and O) the same way
        self.assertEqual(tas.frames_to_sim(tas.expand(['2,R,X','1,L,C'])), ['1,R,X,T,B','1,R,X,T','1,L,Y,B'])
        self.assertEqual(tas.frames_to_sim(tas.expand(['2,O','1,J'])), ['1,C','1','1,J,C'])
        # keys held on or let go: no new press, nothing released
        self.assertEqual(tas.frames_to_sim(tas.expand(['2,X,N','1,X','1,X,J'])), ['2,X,T,B,N','1,X,T,B','1,X,T,B,J,C'])
        # two presses on consecutive frames from different keys cannot both be expressed: the later one is reported
        lost = []
        self.assertEqual(tas.frames_to_sim(tas.expand(['1,X','1,N']), lost=lost), ['1,X,T,B','1,N,T'])
        self.assertEqual(lost, [1])

    def test_windows_release_a_button_for_a_press_in_the_next_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'route.tas'
            path.write_text('3,X\n1,N\n1,X\n1,N\n', encoding='utf-8')
            document = tas.load(path)
        first = tas.window(document, 0, 3, input_format='celeste_ai')
        self.assertEqual(first['inputs'], ['2,X,T,B','1,X,B'])
        self.assertNotIn('lost_presses', first['input_source'])
        self.assertEqual(tas.window(document, 3, 1, input_format='celeste_ai')['inputs'], ['1,N,T'])
        rest = tas.window(document, 3, 3, input_format='celeste_ai')
        self.assertEqual(rest['inputs'], ['1,N,T','1,X,T,B','1,N,T'])
        self.assertEqual(rest['input_source']['lost_presses'], [[3,0],[4,0]])
        self.assertEqual(parse_plan(json.loads(json.dumps(rest))).input_source['lost_presses'], [[3,0],[4,0]])

    def test_unknown_formats_commands_and_analog_are_explicit_errors(self):
        for value in ('tas','TAS','',None):
            with self.assertRaises(ValueError):tas.check_format(value)
        for segment in ('console load 1','Read,other.tas','Set,CheatMode,true','1,F,90','1,P,A','1,Y','-1,J'):
            with self.assertRaises(ValueError):tas.expand([segment])
        with self.assertRaises(ValueError):tas.expand(['1000001'])

    def test_file_selection_retains_source_lines_offsets_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'route.tas'
            path.write_text('console load 1\n# start\n  2,J\n3,C # second dash\nChapterTime: 0:00.085(5)\n',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'route.tas:1'):tas.load(path)
            document=tas.load(path,start_line=2)
            self.assertEqual(document['frames'],['J','J','C','C','C'])
            plan=tas.window(document,offset=1,count=3)
            self.assertEqual(plan['inputs'],['1,J','2,C'])
            self.assertEqual(plan['input_source']['locations'],[[3,1],[4,0],[4,1]])
            self.assertEqual(plan['input_source']['offset'],1)
            self.assertEqual(plan['input_source']['total'],5)
            self.assertEqual(len(document['metadata']),1)
            parsed=parse_plan(json.loads(json.dumps(plan)))
            self.assertEqual(parsed.input_format,'celeste_tas')
            self.assertEqual(tas.window(document,offset=4,count=600)['inputs'],['1,C'])
            with self.assertRaises(ValueError):tas.window(document,offset=5)


class TasPauseTests(unittest.TestCase):
    """StunPause (Input mode) and SaveAndQuitReenter expand like CelesteTAS; the simulator gets the same game keys."""
    def load(self, text, **options):
        directory = tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        path = Path(directory.name)/'route.tas';path.write_text(text, encoding='utf-8')
        return tas.load(path, **options)

    def test_stun_pause_inserts_a_pause_cycle_every_two_frames(self):
        document = self.load('3,R\nStunPause\n   5,R,J\n   SkipInput\n   2,L\n   3,R\nEndStunPause\n2,J\n')
        self.assertEqual(tas.compress(document['frames']),
                         ['3,R','1,S,N','10,O','2,R,J','1,S,N','10,J','2,R,J','1,S,N','10,J','1,R,J','2,L','1,R','1,S,N','10,O','2,R','2,J'])
        self.assertEqual(document['locations'][3:5], [(2,0),(2,1)])
        self.assertEqual(document['locations'][14], (3,0))
        # O confirms the menu, then J (also confirm) goes down while O is held: CelesteTAS sees a confirm press there,
        # so the single C is released on the last O frame
        self.assertEqual(tas.frames_to_sim(document['frames'][3:16]), ['1,P,N,T','9,C','1','2,R,J,C'])
        later = self.load('StunPause\n4,R\nSkipInput,3,1\n6,R\nEndStunPause\n')
        # SkipInput,3,1: after one more frame the next pause comes 3 frames later (CelesteTAS AutoInput SkipFrames)
        self.assertEqual(tas.compress(later['frames']), ['1,S,N','10,O','2,R','1,S,N','10,O','2,R','1,S,N','10,O','5,R','1,S,N','10,O','1,R'])

    def test_stun_pause_errors_are_explicit(self):
        for text, message in (('StunPause, Simulate\n1,R\nEndStunPause\n','Simulate'),('StunPauseMode, Simulate\nStunPause\n1\nEndStunPause\n','Simulate'),
                              ('StunPause\nStunPause\n','nested'),('StunPause\n1,R\n','EndStunPause'),('SkipInput\n1\n','outside')):
            with self.assertRaisesRegex(ValueError,message):self.load(text)

    def test_save_and_quit_boundary_keeps_the_wipe_and_ends_windows(self):
        document = self.load('1,S\n1,D\n1,O\nSaveAndQuitReenter\n4,R\n')
        self.assertEqual(tas.compress(document['frames']), ['1,S','1,D','1,O','31','4,R'])
        self.assertEqual(document['metadata'], [{'line':4,'text':'SaveAndQuitReenter','save_quit_reenter':34}])
        plan = tas.window(document, input_format='celeste_ai')
        self.assertEqual(plan['inputs'], ['1,P','1,D','1,C','31'])
        self.assertTrue(plan['input_source']['save_quit_reenter'])
        self.assertEqual(plan['input_source']['following_location'], [5,0])
        self.assertEqual(len(plan['input_source']['locations']), 34)
        self.assertEqual(parse_plan(json.loads(json.dumps(plan))).input_format, 'celeste_ai')
        self.assertEqual(tas.window(document, offset=34)['inputs'], ['4,R'])


class TasAnalogTests(unittest.TestCase):
    """F lines follow CelesteTAS AnalogHelper; values here were cross-checked against its C# code."""
    def test_cardinals_and_ignore_mode_keep_exact_unit_vectors(self):
        self.assertEqual(tas.feather_vector(0),(0.0,1.0))
        self.assertEqual(tas.feather_vector(90),(1.0,0.0))
        self.assertEqual(tas.feather_vector(180),(0.0,-1.0))
        self.assertEqual(tas.feather_vector(270,0.5),(-0.5,0.0))
        self.assertEqual(tas.feather_vector(400),(0.0,1.0))           # clamped to 360
        self.assertEqual(tas.stick_token(0,0.69),'A:0:0.69')

    def test_matches_celestetas_bit_for_bit(self):
        import struct
        cases=(('Ignore','281','0.8',-1085732471,1042042764),('Ignore','110.946','0.5',1055855932,-1103689561),
               ('Circle','341.34','0.19',-1116138936,1043878262),('Circle','141.26203','0.9585',1058638489,-1086364083),
               ('Square','224.74','0.3',-1082281922,-1082130432),('Square','-5','0.6',924927158,1065353216),
               ('Precise','338.19289','1',-1103112537,1055898277),('Precise','200.125','0.8977',-1099008158,-1087530222),
               ('Precise','224.9','1.2',-1083119496,-1083064286),('Precise','65.53949','0.53',1053004474,0),
               ('Square','45','0',0,0))
        for mode,angle,magnitude,x,y in cases:
            got=tas.feather_vector(float(angle),float(magnitude),mode)
            self.assertEqual(tuple(struct.unpack('<i',struct.pack('<f',v))[0] for v in got),(x,y),(mode,angle,magnitude))

    def test_quantized_modes_land_on_sixteen_bit_stick_values(self):
        for mode in ('Circle','Square','Precise'):
            for angle,magnitude in ((7.87543,1),(45,1),(200.125,0.5),(341.34,0.69)):
                for value in tas.feather_vector(angle,magnitude,mode):
                    if value == 0:continue               # below the dead zone (Precise can give up an axis)
                    raw=(abs(value)*(1-0.239532471)+0.239532471)*32767
                    self.assertAlmostEqual(raw,round(raw),delta=0.01,msg=(mode,angle,magnitude,value))
        self.assertNotEqual(tas.feather_vector(7.87543,1,'Circle'),tas.feather_vector(7.87543,1,'Ignore'))
        self.assertEqual(tas.feather_vector(45,1,'Square'),(1.0,1.0))
        self.assertEqual(tas.stick_token(270,0.5,'Precise'),'A:-0.3425298:0')

    def test_file_analog_mode_lines_and_feather_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'feather.tas'
            path.write_text('2,R,J\nAnalogMode, Precise\n1,F,7.87543,X\n analogmode,ignore\n2,F,90\n1,F\n',encoding='utf-8')
            document=tas.load(path)
            precise=tas.stick_token(7.87543,1,'Precise')[2:]
            self.assertEqual(document['frames'],['R,J','R,J','X,F:'+precise,'F:1:0','F:1:0','F:0:1'])
            self.assertEqual(document['analog_mode'],'Ignore')
            self.assertEqual([item.get('analog_mode') for item in document['metadata']],['Precise','Ignore'])
            with self.assertRaisesRegex(ValueError,'celeste_ai'):tas.window(document)
            plan=tas.window(document,input_format='celeste_ai')
            self.assertEqual(plan['inputs'],['2,R,J,C','1,X,T,B,A:'+precise,'2,A:1:0','1,A:0:1'])
            self.assertEqual(plan['input_source']['locations'][2],[3,0])
            self.assertEqual(parse_plan(json.loads(json.dumps(plan))).input_format,'celeste_ai')
            self.assertEqual(tas.window(document,count=2)['inputs'],['2,R,J'])
            later=tas.load(path,start_line=3,analog_mode='Square')
            self.assertEqual(later['frames'][0],'X,F:'+tas.stick_token(7.87543,1,'Square')[2:])
            path.write_text('1,F,45,L\n',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'L/R/U/D'):tas.load(path)
            path.write_text('AnalogMode, Diagonal\n',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'AnalogMode'):tas.load(path)

    def test_act_validation_accepts_raw_stick_tokens(self):
        from orchestrator.game_session import check_analog_token
        check_analog_token('A:0.083201684:0.60149676');check_analog_token('A:-1:0');check_analog_token('A:45')
        for token in ('A:1.5:0','A:0:-1.01','A:0:0:0','A:x:0','A:nan:0','A:inf'):
            with self.assertRaises(ActError):check_analog_token(token)


class TasSessionTests(unittest.TestCase):
    setUp=cutscene_test.CutsceneTests.setUp
    tearDown=cutscene_test.CutsceneTests.tearDown

    def test_act_forwards_format_retains_cursor_and_does_not_auto_advance(self):
        self.s.cfg.thought_lead_s=0;self.s.cfg.min_frames_per_act=1
        self.s.workspace=self.path
        (self.path/'game').mkdir()
        self.s._input_formats=['celeste_ai','celeste_tas']
        self.s.last_obs={'scene':'Level','controllable':True,'level':{}}
        obs={'scene':'Level','controllable':False,'input_format':'celeste_tas','level':{'inCutscene':True}}
        def call(command,**args):
            if command=='deactivate':return {}
            self.assertEqual(command,'step')
            self.assertEqual(args['input_format'],'celeste_tas')
            self.assertNotIn('story_decision',args['stop_on'])
            return {'obs':copy.deepcopy(obs),'result':{'stop':'room','consumed':2,'planned':6,'events':[]}}
        self.s.client=Mock(call=call)
        source={'offset':10,'total':20,'locations':[[4,0],[4,1],[5,0],[5,1],[5,2],[5,3]],'path':'route.tas','sha256':'abc'}
        plan=parse_plan({'inputs':['2,J','4,C'],'input_format':'celeste_tas','input_source':source})
        with patch.object(self.s,'resolve_plan_file',return_value=plan),patch.object(self.s,'_auto_advance') as auto:
            result=self.s.act(None,'按参考输入推进并保留未执行的后缀',None,plan_file='route.json')
        auto.assert_not_called()
        self.assertEqual(result.result['input_cursor']['next'],12)
        self.assertEqual(result.result['input_cursor']['next_location'],[5,0])
        self.assertEqual(result.result['remaining_inputs'],['4,C'])
        self.assertEqual(result.auto_frames,0)
        self.assertIn('TAS输入游标',describe_step(result.result))
        saved=json.loads((self.path/'game/last_act.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['result']['input_cursor']['next'],12)

    def test_converted_feather_window_keeps_source_cursor(self):
        self.s.cfg.thought_lead_s=0;self.s.cfg.min_frames_per_act=1
        self.s.workspace=self.path
        (self.path/'game').mkdir()
        self.s.last_obs={'scene':'Level','controllable':True,'level':{}}
        obs={'scene':'Level','controllable':True,'level':{}}
        sent=[]
        def call(command,**args):
            if command=='deactivate':return {}
            if command=='hello':return {'bridge':'1.26.0','raw_stick':True}
            self.assertEqual(command,'step');sent.append(args)
            return {'obs':copy.deepcopy(obs),'result':{'stop':'room','consumed':3,'planned':5,'events':[]}}
        self.s.client=Mock(call=call)
        source={'offset':0,'total':9,'locations':[[3,0],[3,1],[5,0],[5,1],[5,2]],'path':'feather.tas','sha256':'abc'}
        plan=parse_plan({'inputs':['2,X,T,A:0.083201684:0.60149676','3,A:1:0'],'input_source':source})
        with patch.object(self.s,'resolve_plan_file',return_value=plan):
            result=self.s.act(None,'按人类 TAS 的羽毛段推进',None,plan_file='feather.json')
        self.assertEqual(sent[0]['input_format'] if 'input_format' in sent[0] else 'celeste_ai','celeste_ai')
        self.assertEqual(result.result['input_cursor']['next'],3)
        self.assertEqual(result.result['input_cursor']['next_location'],[5,1])
        self.assertEqual(result.result['remaining_inputs'],['2,A:1:0'])

    def test_older_bridge_rejects_raw_stick_before_any_step(self):
        self.s.client=Mock(call=Mock(return_value={'bridge':'1.25.0'}))
        self.s.last_obs={'scene':'Level','controllable':True,'level':{}}
        with self.assertRaisesRegex(ActError,'1.26.0'):
            self.s.act(['3,A:1:0'],'按摇杆原值推进',None)
        self.assertEqual(self.s.client.call.call_args_list[0].args[0],'hello')
        self.assertFalse(any(call.args[0]=='step' for call in self.s.client.call.call_args_list))

    def test_tas_plan_mode_runs_through_pause_without_forced_stop(self):
        self.s.cfg.thought_lead_s=0;self.s.cfg.min_frames_per_act=1
        self.s._input_formats=['celeste_ai','celeste_tas']
        self.s.last_obs={'scene':'Level','controllable':True,'level':{}}
        stops=[]
        def call(command,**args):
            if command=='deactivate':return {}
            stops.append(args['stop_on'])
            return {'obs':{'scene':'Level','controllable':True,'level':{}},'result':{'stop':'done','consumed':13,'planned':13,'events':[]}}
        self.s.client=Mock(call=call)
        self.s.act(['1,S,N','10,O','2,R'],'StunPause 一周期',None,input_format='celeste_tas',transition_input='plan')
        self.assertNotIn('uncontrollable',stops[0])
        self.s.act(['1,S,N','10,O','2,R'],'StunPause 一周期',None,input_format='celeste_tas')
        self.assertIn('uncontrollable',stops[1])

    def test_save_and_quit_in_progress_is_not_an_attempt_ending(self):
        from orchestrator.segments import Piece
        self.s.speedrun_target_ticks=200;self.s.piece=Piece(1)
        for scene in ('LevelExit','Overworld','LevelEnter'):
            obs={'scene':scene,'menu':{'current':'OuiMainMenu'},'saveQuitPending':True}
            self.assertFalse(self.s._speedrun_retry_ending(obs))
        self.assertTrue(self.s._speedrun_retry_ending({'scene':'LevelExit'}))

    def test_older_bridge_rejects_tas_before_any_step(self):
        self.s.client=Mock(call=Mock(return_value={}))
        with self.assertRaisesRegex(ActError,'1.0.20'):
            self.s.act(['1,C'],'按第二冲刺键测试输入',None,input_format='celeste_tas')
        self.assertEqual(self.s.client.call.call_args_list[0].args[0],'hello')
        self.assertFalse(any(call.args[0]=='step' for call in self.s.client.call.call_args_list))

    def test_invalid_source_cursor_is_rejected_before_gameplay(self):
        self.s._input_formats=['celeste_ai','celeste_tas']
        plan=parse_plan({'input_format':'celeste_tas','inputs':['2,J'],
                         'input_source':{'offset':0,'total':2,'locations':[[1,0]]}})
        with self.assertRaisesRegex(ActError,'input_source'):self.s._check_plan(plan)

    def test_tas_observe_does_not_advance_typing_or_animation(self):
        obs={'scene':'Level','input_format':'celeste_tas','level':{'inCutscene':True}}
        self.s.client=Mock(call=Mock(return_value={'obs':obs}))
        with patch.object(self.s,'_auto_advance') as auto:
            self.s.observe()
        auto.assert_not_called()

    def test_old_tool_signature_executes_tas_declared_in_json_plan(self):
        import asyncio
        from orchestrator.server import build_server
        self.s.cfg.thought_lead_s=0;self.s.cfg.min_frames_per_act=1;self.s.workspace=self.path
        (self.path/'game').mkdir()
        (self.path/'tas-plan.json').write_text(json.dumps({'input_format':'celeste_tas','inputs':['1,C']}),encoding='utf-8')
        self.s._input_formats=['celeste_ai','celeste_tas']
        obs={'scene':'Overworld','input_format':'celeste_tas','menu':{'current':'OuiChapterPanel'},'level':None,'player':None}
        calls=[]
        def call(command,**options):
            if command=='deactivate':return {}
            calls.append((command,options))
            return {'obs':obs,'result':{'stop':'done','consumed':1,'planned':1,'events':[]}}
        self.s.client=Mock(call=call)
        server=build_server(self.s)
        result=asyncio.run(server.call_tool('act',{'plan_file':'tas-plan.json','thought':'使用计划中声明的TAS第二冲刺输入'}))
        self.assertEqual(calls[0][1]['input_format'],'celeste_tas')
        self.assertIn('TAS输入游标',result.content[0].text)
