import unittest, app
class AgentTests(unittest.TestCase):
    def setUp(self): self.rows=[dict(zip(app.FIELDS,r),id=i) for i,r in enumerate(app.DEMO,1)]
    def test_ranking(self): self.assertEqual(app.matches(self.rows[0],self.rows)[0][1]['id'],2)
    def test_category(self): self.assertIsNone(app.score(self.rows[0],self.rows[3]))
    def test_same_kind(self): self.assertIsNone(app.score(self.rows[0],self.rows[4]))
    def test_reverse(self): self.assertEqual(app.score(self.rows[0],self.rows[1]),app.score(self.rows[1],self.rows[0]))
    def test_date(self): self.assertIsNone(app.score(self.rows[0],dict(self.rows[1],day='2026-11-01')))
    def test_cosine(self): self.assertAlmostEqual(app.cosine('blue bag','bag blue'),1)
    def test_matching_preserves_indic_words_and_vowel_signs(self):
        for name, different in [('चाबी', 'चाबा'), ('ಬೀಗ', 'ಬಾಗ')]:
            with self.subTest(name=name):
                self.assertAlmostEqual(app.cosine(name, name), 1)
                self.assertEqual(app.cosine(name, different), 0)
if __name__=='__main__': unittest.main()
