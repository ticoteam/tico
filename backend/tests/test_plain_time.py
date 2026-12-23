from backend.plain_time import day_time, minutes_words


def test_a_stored_time_reads_with_its_day_and_never_as_a_stamp():
    assert day_time("2026-11-13T13:01:22.000000Z") == "Nov 13, 13:01 UTC"
    assert day_time("2026-11-13T22:01:00-08:00") == "Nov 14, 06:01 UTC"  # another zone is turned to UTC
    assert (day_time("soon"), day_time(None)) == ("soon", "")


def test_a_length_of_time_reads_in_its_largest_whole_unit():
    assert [minutes_words(n) for n in (0, 119, 120, 2879, 2880, 26257)] == [
        "0 min",
        "119 min",
        "2 h",
        "47 h",
        "2 days",
        "18 days",
    ]
