"""Backpressure accounting, independent of device state and authorization."""

from custom_components.weber_connect.read_pacing import STATUS_INTERVAL, ReadPacing


def test_one_prompt_burst_cannot_free_space_for_another_read():
    pacing = ReadPacing(STATUS_INTERVAL)
    pacing.defer(8)
    for kind, now in [(0x05, 1), (0x07, 2), (0x0E, 3)]:
        pacing.sent(kind, now, new_check=False)
    for _ in range(4):
        pacing.report(prompt=True, changing=True, after_command=False)
    pacing.followup_answer()
    assert pacing.read_at == 9.25
    assert pacing.send_at < 3
    pacing.sent(0x0E, 4, new_check=False)
    assert pacing.send_at == 9.25
    assert pacing.reply(0x0E, 25) == 3
    assert pacing.reply(0x0E, 33) == 4


def test_missing_one_question_without_other_traffic_does_not_block_the_next_turn():
    pacing = ReadPacing(STATUS_INTERVAL)
    pacing.sent(0x0E, 1, new_check=True)
    pacing.sent(0x0E, 11, new_check=False)
    pacing.missed_check()
    assert not pacing.busy
    assert pacing.read_at < 11
