import unicodedata
import unittest

from nas_path import is_same_name_candidate, match_folder, next_free_name, parse_course_name, safe_file_name


def NFD(text):
    """Mac에서 만든 폴더·파일 이름처럼 자모를 풀어 쓴 형태"""
    return unicodedata.normalize('NFD', text)


class NasPathTest(unittest.TestCase):
    def test_regular_semester_course_name_is_parsed(self):
        self.assertEqual(parse_course_name('2026-2 응용전산물리 (001)'), ('2026년 2학기', '응용전산물리'))
        self.assertEqual(parse_course_name('2026-1 물리학 1 (011)'), ('2026년 1학기', '물리학 1'))

    def test_season_codes_map_to_summer_and_winter(self):
        self.assertEqual(parse_course_name('2025-3 물리학실험 1 (002)'), ('2025년 여름', '물리학실험 1'))
        self.assertEqual(parse_course_name('2025-4 영어 (001)'), ('2025년 겨울', '영어'))

    def test_academic_year_course_name_is_parsed(self):
        self.assertEqual(parse_course_name('2026학년도 1학기 안전환경교육(정기교육)_저위험연구실'),
                         ('2026년 1학기', '안전환경교육(정기교육)_저위험연구실'))

    def test_unknown_course_name_format_is_none(self):
        self.assertIsNone(parse_course_name('Canvas 사용 안내'))
        self.assertIsNone(parse_course_name('2026-5 이상한 학기 (001)'))

    def test_slash_in_course_title_is_replaced(self):
        # '/'가 그대로 남으면 엉뚱한 폴더 아래에 하위 폴더가 생긴다.
        self.assertEqual(parse_course_name('2026-1 물리학/화학 (011)'), ('2026년 1학기', '물리학_화학'))

    def test_dot_course_title_is_unknown(self):
        self.assertIsNone(parse_course_name('2026-1 .. (011)'))

    def test_course_folder_is_matched_ignoring_spaces(self):
        self.assertEqual(match_folder(['물리학1', '역학'], '물리학 1'), '물리학1')
        self.assertEqual(match_folder(['연구윤리'], '연구 윤리'), '연구윤리')

    def test_exact_course_folder_wins_over_space_insensitive_match(self):
        self.assertEqual(match_folder(['물리학1', '물리학 1'], '물리학 1'), '물리학 1')

    def test_nfd_course_folder_is_returned_as_it_is_on_the_nas(self):
        self.assertEqual(match_folder([NFD('응용전산물리')], '응용전산물리'), NFD('응용전산물리'))

    def test_nfd_semester_folder_is_matched(self):
        self.assertEqual(match_folder([NFD('2026년 1학기')], '2026년 1학기'), NFD('2026년 1학기'))

    def test_unmatched_course_gets_its_own_title(self):
        self.assertEqual(match_folder(['역학'], '외부은하와 우주론'), '외부은하와 우주론')

    def test_same_name_candidates_include_numbered_copies_only(self):
        self.assertTrue(is_same_name_candidate('파동 매뉴얼.pdf', '파동 매뉴얼.pdf'))
        self.assertTrue(is_same_name_candidate('파동 매뉴얼 (2).pdf', '파동 매뉴얼.pdf'))
        self.assertTrue(is_same_name_candidate(NFD('파동 매뉴얼.pdf'), '파동 매뉴얼.pdf'))
        self.assertFalse(is_same_name_candidate('파동 매뉴얼2.pdf', '파동 매뉴얼.pdf'))

    def test_free_name_is_numbered_from_two(self):
        self.assertEqual(next_free_name([], 'a.pdf'), 'a.pdf')
        self.assertEqual(next_free_name(['a.pdf'], 'a.pdf'), 'a (2).pdf')
        self.assertEqual(next_free_name(['a.pdf', 'a (2).pdf'], 'a.pdf'), 'a (3).pdf')
        self.assertEqual(next_free_name(['README'], 'README'), 'README (2)')

    def test_nfd_existing_name_counts_as_taken(self):
        self.assertEqual(next_free_name([NFD('과제.pdf')], '과제.pdf'), '과제 (2).pdf')

    def test_slash_in_display_name_is_replaced(self):
        self.assertEqual(safe_file_name('HW1/HW2 풀이.pdf'), 'HW1_HW2 풀이.pdf')


if __name__ == '__main__':
    unittest.main()
