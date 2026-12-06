from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tests.test_video_access import loadVideoAccessModules


@pytest.fixture
def pilot():
	modules = loadVideoAccessModules()
	api = modules.api
	client = Mock()
	client.evaluate.side_effect = lambda request, **kwargs: api.DecisionResult(
		{key: api.YesNoAnswer(0.03, 0.97) for key in request.questions},
		"gemini-decision-1",
		api.DecisionUsage(100, {"image": 80, "text": 20}),
		1.2,
	)
	image = SimpleNamespace(
		width=500,
		height=1000,
		save=Mock(side_effect=lambda stream, **kwargs: stream.write(b"full-frame")),
		crop=Mock(
			return_value=SimpleNamespace(
				width=500,
				height=300,
				mode="RGB",
				tobytes=Mock(side_effect=[bytes([i]) for i in range(16)]),
				save=Mock(side_effect=lambda stream, **kwargs: stream.write(b"candidate-region")),
			)
		),
	)
	return SimpleNamespace(modules=modules, client=client, image=image, box=(0, 700, 500, 1000))


def finish(observer):
	observer._thread.join(2)
	assert not observer._thread.is_alive()


def test_checks_are_nonblocking_single_flight_and_keep_source_frame(pilot):
	p = pilot
	entered, release = Event(), Event()
	result = p.client.evaluate.side_effect

	def evaluate(request, **kwargs):
		entered.set()
		assert release.wait(2)
		return result(request, **kwargs)

	p.client.evaluate.side_effect = evaluate
	records = []
	observer = p.modules.decision.SubtitleAreaObserver(p.client, Event(), records.append)
	try:
		observer.observe(p.image, p.box, hasText=True, cycle=1)
		assert entered.wait(2)
		with patch.object(p.modules.decision.time, "monotonic", return_value=float("inf")):
			for cycle in range(2, 12):
				observer.observe(p.image, (0, 800, 500, 1000), hasText=False, cycle=cycle)
		assert p.client.evaluate.call_count == 1
		assert not records
	finally:
		release.set()
		finish(observer)
	assert len(records) == 1
	assert records[0]["cycle"] == 1
	assert records[0]["box"] == p.box
	assert records[0]["missingText"] is False
	assert records[0]["probabilities"]["region_covers_subtitles"] == 0.03
	assert records[0]["inputTokens"] == 100
	assert records[0]["elapsedSeconds"] == 1.2
	request = p.client.evaluate.call_args.args[0]
	assert "500 by 1000" in request.input[0]
	assert "(0, 700, 500, 1000)" in request.input[0]
	assert request.input[1].data == b"full-frame"
	assert request.input[3].data == b"candidate-region"
	assert p.client.evaluate.call_args.kwargs["timeout"] == 15
	p.image.crop.assert_called_once_with(p.box)
	assert p.client.evaluate.call_count == 1  # No queued work from later OCR cycles.


def test_decision_checks_actual_disjoint_crops_and_requested_language(pilot):
	p = pilot
	boxes = ((10, 100, 200, 140), (30, 800, 300, 850))
	request = p.modules.decision.buildSubtitleAreaRequest(p.image, p.box, regions=boxes, language="zh")
	assert [call.args[0] for call in p.image.crop.call_args_list] == list(boxes)
	assert len([item for item in request.input if isinstance(item, p.modules.api.DecisionImage)]) == 3
	assert "'zh'" in request.input[0]
	assert "requested" in request.questions["subtitles_present"].instructions


def test_empty_episode_requires_four_results_and_obeys_cooldown(pilot):
	p = pilot
	records = []
	observer = p.modules.decision.SubtitleAreaObserver(p.client, Event(), records.append)
	with patch.object(p.modules.decision.time, "monotonic", return_value=0) as now:
		observer.observe(p.image, p.box, hasText=True, cycle=1)
		finish(observer)
		for cycle in range(2, 10):
			observer.observe(p.image, p.box, hasText=False, cycle=cycle)
		assert p.client.evaluate.call_count == 1
		now.return_value = 30
		observer.observe(p.image, p.box, hasText=False, cycle=10)
		finish(observer)
		now.return_value = 90
		observer.observe(p.image, p.box, hasText=False, cycle=11)
		finish(observer)
		assert p.client.evaluate.call_count == 3
		now.return_value = 95
		observer.observe(p.image, p.box, hasText=True, cycle=20)
		for cycle in range(21, 24):
			observer.observe(p.image, p.box, hasText=False, cycle=cycle)
		assert p.client.evaluate.call_count == 3
		observer.observe(p.image, p.box, hasText=False, cycle=24)
		finish(observer)
	assert [record["cycle"] for record in records] == [1, 10, 11, 24]
	assert [record["reason"] for record in records] == ["startup", "missing-text", "periodic", "missing-text"]
	assert [record["missingText"] for record in records] == [False, True, True, True]


@pytest.mark.parametrize("stopSession", [False, True])
def test_stopping_cancels_inflight_check_and_discards_late_result(pilot, stopSession):
	p = pilot
	entered, release, session, cancelled = Event(), Event(), Event(), Event()
	result = p.client.evaluate.side_effect

	def evaluate(request, *, cancelCheck, **kwargs):
		entered.set()
		assert release.wait(2)
		with pytest.raises(p.modules.runtime.CancellationError):
			cancelCheck()
		cancelled.set()
		return result(request)

	p.client.evaluate.side_effect = evaluate
	records = []
	observer = p.modules.decision.SubtitleAreaObserver(p.client, session, records.append)
	try:
		observer.observe(p.image, p.box, hasText=True, cycle=1)
		assert entered.wait(2)
		if stopSession:
			session.set()
		else:
			observer.stop()
	finally:
		release.set()
		finish(observer)
	observer.observe(p.image, p.box, hasText=False, cycle=2)
	assert not records
	assert cancelled.is_set()
	assert p.client.evaluate.call_count == 1
	assert session.is_set() == stopSession


def test_failed_decision_disables_only_checks_and_tracks_requested_language(pilot, caplog):
	p = pilot
	runtime = p.modules.runtime
	controller = runtime.VideoAccessController()
	controller._selectCaptureWindow()
	controller._box = p.box
	controller._subtitleLanguage = "zh"
	controller._languageTops = {"zh": 700, "en": 800}
	controller._regions = [
		p.modules.subtitles.SubtitleRegion((0, 700, 110, 750), "zh"),
		p.modules.subtitles.SubtitleRegion((0, 820, 110, 870), "en"),
	]
	value = SimpleNamespace(
		text="Hello",
		data=[[{"text": "Hello", "x": 0, "y": 430, "width": 100, "height": 30}]],
	)
	controller._request = Mock(return_value=value)
	observer = controller._decisionObserver = runtime.SubtitleAreaObserver(
		p.client,
		controller._stopEvent,
		lambda fields: controller._recordDecision(controller._stopEvent, fields),
	)
	p.client.evaluate.side_effect = TimeoutError("sensitive provider response")
	with patch.object(observer, "observe", wraps=observer.observe) as observe:
		assert controller._recognize(p.image, 1)
		finish(observer)
		observe.assert_called_with(
			p.image,
			p.box,
			hasText=False,
			cycle=1,
			regionVersion=0,
			regions=tuple(region.box for region in controller._regions),
			language="zh",
		)
	# The optional service failed, but the selected language is still read normally.
	value.data[0][0]["y"] = 310
	value.data[0][0]["text"] = value.text = "你好"
	assert controller._recognize(p.image, 2)
	assert controller._recognize(p.image, 3)
	assert p.client.evaluate.call_count == 1
	assert "sensitive provider response" not in caplog.text
	assert not controller._stopEvent.is_set()
	assert [call.args[0] for call in runtime.ui.message.call_args_list] == [
		"AI subtitle area checking is unavailable for this session. Subtitle reading will continue.",
		"你好",
	]
	# Queued callbacks from stopped, finished, or previous sessions are ignored.
	fields = {"status": "error"}
	controller._recordDecision(Event(), fields)
	controller._releaseEngines()
	controller._recordDecision(controller._stopEvent, fields)
	controller._decisionObserver = observer
	controller.stop(False)
	controller._recordDecision(controller._stopEvent, fields)
	assert runtime.ui.message.call_count == 2


@pytest.mark.parametrize("enabled, available", [(False, True), (True, True), (True, False)])
def test_start_respects_opt_in_and_missing_credentials_do_not_prevent_ocr(pilot, enabled, available):
	p = pilot
	runtime = p.modules.runtime
	runtime.config.conf["visAwareGeneral"].update(
		videoAccessLocatorEngine="gemini", videoAccessDecisionChecks=enabled
	)
	if not available:
		runtime.createDecisionClient.side_effect = ValueError("no key")
	controller = runtime.VideoAccessController()
	controller._selectCaptureWindow()
	with patch.object(runtime, "Thread") as thread:
		assert controller.start()
		thread.return_value.start.assert_called_once()
		assert (controller._decisionObserver is not None) == (enabled and available)
		assert runtime.createDecisionClient.call_count == int(enabled)
		controller.stop(False)
	controller._releaseEngines()
	assert runtime.ui.message.call_count == int(enabled and not available)


def test_decision_relocation_is_bounded_and_ignores_blank_or_stale_results(pilot):
	p = pilot
	controller = p.modules.runtime.VideoAccessController()
	controller._selectCaptureWindow()
	controller._box = p.box
	controller._regionVersion = 4
	controller._decisionObserver = Mock()
	controller._locate = Mock(return_value=False)
	bad = {"subtitles_present": 0.9, "region_covers_subtitles": 0.1, "unrelated_text_in_region": 0.2}

	def queue(probabilities, version=4):
		controller._recordDecision(
			controller._stopEvent,
			{"status": "ok", "box": p.box, "regionVersion": version, "probabilities": probabilities},
		)

	queue(bad, version=3)
	queue({**bad, "subtitles_present": 0.1})
	assert not controller._applyDecision(p.image, 2)
	controller._locate.assert_not_called()
	for cycle in range(3, 7):
		queue(bad)
		assert not controller._applyDecision(p.image, cycle)
	assert controller._locate.call_count == 2
	assert not controller._regionValid
	good = {"subtitles_present": 0.9, "region_covers_subtitles": 0.85, "unrelated_text_in_region": 0.1}
	queue(good)
	controller._applyDecision(p.image, 7)
	assert controller._regionValid and controller._relocationAttempts == 0
	controller._locate.return_value = True
	queue(bad)
	assert controller._applyDecision(p.image, 8)
	controller._locate.assert_called_with(p.image, validate=True)


@pytest.mark.parametrize("accepted,cancelled", [(False, False), (True, False), (True, True)])
def test_relocation_only_commits_validated_uncancelled_candidate(pilot, accepted, cancelled):
	p = pilot
	controller = p.modules.runtime.VideoAccessController()
	controller._selectCaptureWindow()
	controller._box = p.box
	controller._locator = SimpleNamespace()
	controller._request = Mock(
		side_effect=[
			SimpleNamespace(
				text="Hello", data=[[{"text": "Hello", "x": 100, "y": 450, "width": 300, "height": 40}]]
			),
			SimpleNamespace(text='{"regions":[{"language":"en","line_ids":[0]}]}'),
		]
	)
	controller._decisionObserver = Mock()

	def check(image, box, **kwargs):
		if cancelled:
			controller.stop(False)
		return {
			"status": "ok",
			"probabilities": {
				"subtitles_present": 0.9,
				"region_covers_subtitles": 0.9 if accepted else 0.1,
				"unrelated_text_in_region": 0.1,
			},
		}

	controller._decisionObserver.check.side_effect = check
	if cancelled:
		with pytest.raises(p.modules.runtime.CancellationError):
			controller._locate(p.image, validate=True)
	else:
		assert controller._locate(p.image, validate=True) == accepted
	assert controller._box == ((95, 445, 405, 495) if accepted and not cancelled else p.box)


def test_periodic_checks_include_nonempty_but_wrong_region(pilot):
	p = pilot
	records = []
	observer = p.modules.decision.SubtitleAreaObserver(p.client, Event(), records.append)
	with patch.object(p.modules.decision.time, "monotonic", return_value=0) as now:
		observer.observe(p.image, p.box, hasText=True, cycle=1)
		finish(observer)
		now.return_value = 29
		observer.observe(p.image, p.box, hasText=True, cycle=2)
		assert p.client.evaluate.call_count == 1
		now.return_value = 30
		observer.observe(p.image, p.box, hasText=True, cycle=3)
		finish(observer)
	assert [r["reason"] for r in records] == ["startup", "periodic"]


def test_live_layout_change_scores_trigger_correction_without_treating_blank_as_failure(pilot):
	policy = pilot.modules.decision
	# Real full-screen to window transition: old crop missed both subtitle lines.
	changed = {
		"subtitles_present": 0.84826,
		"region_covers_subtitles": 0.38201,
		"unrelated_text_in_region": 0.24623,
	}
	assert policy.needsRelocation(changed)
	assert not policy.acceptsLocation(changed)
	# A later live check was ambiguous, while four crop OCR results were empty.
	assert policy.needsRelocation({**changed, "region_covers_subtitles": 0.50814}, missingText=True)
	assert not policy.needsRelocation({**changed, "subtitles_present": 0.23}, missingText=True)
	# A large-font valid crop and a frame with no subtitles must not relocate.
	assert not policy.needsRelocation(
		{
			"subtitles_present": 0.82196,
			"region_covers_subtitles": 0.68257,
			"unrelated_text_in_region": 0.21034,
		}
	)
	assert not policy.needsRelocation(
		{
			"subtitles_present": 0.23174,
			"region_covers_subtitles": 0.24477,
			"unrelated_text_in_region": 0.25595,
		}
	)


def test_empty_ocr_evidence_overrides_a_positive_area_score(pilot):
	p = pilot
	controller = p.modules.runtime.VideoAccessController()
	controller._box = p.box
	controller._decisionObserver = Mock()
	controller._locate = Mock(return_value=False)
	controller._recordDecision(
		controller._stopEvent,
		{
			"status": "ok",
			"box": p.box,
			"regionVersion": 0,
			"missingText": True,
			"probabilities": {
				"subtitles_present": 0.9,
				"region_covers_subtitles": 0.85,
				"unrelated_text_in_region": 0.1,
			},
		},
	)
	assert not controller._applyDecision(p.image, 3)
	controller._locate.assert_called_once_with(p.image, validate=True)
	assert not controller._regionValid


def test_missing_text_fallback_waits_for_sustained_gap_and_preserves_rejected_region(pilot):
	p = pilot
	c = p.modules.runtime.VideoAccessController()
	c._selectCaptureWindow()
	c._box = p.box
	c._regions = [p.modules.subtitles.SubtitleRegion((0, 700, 500, 750), "zh")]
	c._subtitleLanguage = "zh"
	c._decisionObserver = Mock()
	c._locate = Mock(return_value=False)
	value = SimpleNamespace(
		text="字幕", data=[[{"text": "字幕", "x": 100, "y": 310, "width": 100, "height": 40}]]
	)
	c._request = Mock(return_value=value)
	with patch.object(p.modules.runtime.time, "monotonic", return_value=100) as now:
		assert c._recognize(p.image, 1)
		p.modules.runtime.ui.message.assert_called_once_with("字幕")
		value.text, value.data = "", []
		for cycle in range(2, 8):
			now.return_value = 100 + cycle
			assert c._recognize(p.image, cycle)
		c._locate.assert_not_called()
		now.return_value = 130
		assert c._recognize(p.image, 8)
		c._locate.assert_called_once_with(p.image, validate=True)
		c._regionValid = False
		now.return_value = 200
		assert c._recognize(p.image, 9)
		assert c._locate.call_count == 1
		assert not c._regionValid
	p.modules.runtime.ui.message.assert_called_once_with("字幕")


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "failed", "stopped"])
def test_low_decision_score_does_not_block_validated_missing_text_recovery(pilot, outcome):
	p = pilot
	m = p.modules.runtime
	c = m.VideoAccessController()
	c._selectCaptureWindow()
	c._box = p.box
	c._regions = [p.modules.subtitles.SubtitleRegion(p.box, "zh")]
	c._languageTops = {"zh": 700}
	c._subtitleLanguage = "zh"
	c._locator = SimpleNamespace()
	c._missingResults = 3
	c._nextLocationAt = 30
	oldRegions = c._regions
	empty = SimpleNamespace(text="", data=[])
	candidate = SimpleNamespace(
		text="新字幕", data=[[{"text": "新字幕", "x": 100, "y": 450, "width": 300, "height": 40}]]
	)
	selection = SimpleNamespace(text='{"regions":[{"language":"zh","line_ids":[0]}]}')
	c._request = Mock(side_effect=[empty, candidate, selection])
	observer = c._decisionObserver = m.SubtitleAreaObserver(p.client, c._stopEvent, Mock())
	observer.observe = Mock()
	# 视频号换视频后的实测分数：旧框外有字幕，但不足以触发 Decision 重定位。
	c._recordDecision(
		c._stopEvent,
		{
			"status": "ok",
			"box": p.box,
			"regionVersion": 0,
			"missingText": True,
			"probabilities": {
				"subtitles_present": 0.4283,
				"region_covers_subtitles": 0.2935,
				"unrelated_text_in_region": 0.1742,
			},
		},
	)
	assert not c._applyDecision(p.image, 4)
	c._request.assert_not_called()

	def evaluate(request, **kwargs):
		if outcome == "failed":
			raise TimeoutError("candidate check failed")
		if outcome == "stopped":
			c.stop(False)
		probabilities = {
			"subtitles_present": 0.9,
			"region_covers_subtitles": 0.9 if outcome != "rejected" else 0.1,
			"unrelated_text_in_region": 0.1,
		}
		return p.modules.api.DecisionResult(
			{key: p.modules.api.YesNoAnswer(value, 1 - value) for key, value in probabilities.items()},
			"gemini-decision-1",
			p.modules.api.DecisionUsage(100, {}),
			1.2,
		)

	p.client.evaluate.side_effect = evaluate
	with patch.object(m.time, "monotonic", return_value=30) as now:
		if outcome == "stopped":
			with pytest.raises(m.CancellationError):
				c._recognize(p.image, 4)
		else:
			assert c._recognize(p.image, 4)
		p.client.evaluate.assert_called_once()
		assert c._missingLocationAttempts == 1
		assert c._subtitleLanguage == "zh"
		if outcome == "accepted":
			assert c._box == (95, 445, 405, 495)
			assert c._regionVersion == 1
			m.ui.message.assert_not_called()  # 定位使用的旧帧不朗读。
			# 旧框的延迟检查不能使已接受的新框失效。
			c._decisionResults.put({"box": p.box, "regionVersion": 0})
			assert not c._applyDecision(p.image, 5)
			assert c._regionValid
			c._request.side_effect = [
				SimpleNamespace(
					text="恢复后的字幕",
					data=[[{"text": "恢复后的字幕", "x": 100, "y": 55, "width": 300, "height": 40}]],
				)
			]
			assert c._recognize(p.image, 5)
			m.ui.message.assert_called_once_with("恢复后的字幕")
			assert c._missingLocationAttempts == 0
		else:
			assert c._box == p.box and c._regions is oldRegions
			assert c._languageTops == {"zh": 700} and c._regionVersion == 0
		if outcome == "failed":
			# 检查服务停用后再次兜底，不应把它的取消当成整个会话被停止。
			c._request.side_effect = [empty, candidate, selection]
			now.return_value = 60
			assert c._recognize(p.image, 5)
			assert not c._stopEvent.is_set()
			assert c._box == p.box
			p.client.evaluate.assert_called_once()
		assert not any("新字幕" in call.args[0] for call in m.ui.message.call_args_list)
