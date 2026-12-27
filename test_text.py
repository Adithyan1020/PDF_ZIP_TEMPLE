"""Run:  python -m unittest   Checks that text comes out of a PDF exactly as printed."""
import copy
import io
import tempfile
import unittest
import zipfile

import pymupdf

import app as webapp
import builder
import extractor
import verify

MID = 306


def words(page, x, y, text, gap, size=11.5):
    """Write a justified line the way the real PDFs do: one word at a time."""
    for word in text.split():
        page.insert_text((x, y), word, fontsize=size)
        x += pymupdf.get_text_length(word, fontsize=size) + gap


def sample(title_size=26, bullet_gap=13.5):
    doc = pymupdf.open()
    for number in ("401", "402"):
        page = doc.new_page(width=612, height=792)
        page.insert_text((300, 20), number, fontsize=18)
        page.insert_text((61, 80), f"Sree {number} Temple", fontsize=title_size, fontname="hebo")
        page.insert_text((61, 105), "Ranni, Kerala.", fontsize=19, fontname="hebo")
        # right column first in reading order, starting just left of the usual place
        words(page, 295, 140, "The right column starts here and later the", 5)
        words(page, 295, 155, "royal family gave the land to this", 5)
        words(page, 61, 330, "Devaswom board which has two", 5)
        words(page, 61, 345, "Rakthapushpanjali, Neyyabhishekam,", 64)
        words(page, 61, 360, "and more.", 5)
        page.insert_text((61, 420), "Key highlight", fontsize=11.5, fontname="hebo")
        for y, first, second in ((440, "Located 12 km from Karukachal, 19 km from", "Kottayam."),
                                 (470, "Accommodation and food facilities are", "available.")):
            page.draw_circle((70, y - 4), 2, fill=(0, 0, 0))
            words(page, 79, y, first, bullet_gap)
            words(page, 79, y + 14.7, second, 4)
    return doc.tobytes()


def read(data):
    with tempfile.TemporaryDirectory() as folder:
        path = f"{folder}/a.pdf"
        with open(path, "wb") as f:
            f.write(data)
        articles = extractor.extract(path, folder)["articles"]
        with pymupdf.open(path) as doc:
            return articles, verify.check(doc, articles)


class TextTest(unittest.TestCase):
    def test_text_is_exact(self):
        for size in (26, 19):                       # 19: title no larger than the location
            for gap in (3, 8, 11, 13.5, 16):        # bullets ending before, on, after the middle
                with self.subTest(size=size, gap=gap):
                    articles, problems = read(sample(size, gap))
                    self.assertEqual(problems, [[], []])
                    self.assertEqual([a.number for a in articles], ["401", "402"])
                    self.assertEqual(articles[1].paragraphs, [
                        "The right column starts here and later the royal family gave the land to this "
                        "Devaswom board which has two Rakthapushpanjali, Neyyabhishekam, and more."])
                    self.assertEqual(articles[1].highlights, [
                        "Located 12 km from Karukachal, 19 km from Kottayam.",
                        "Accommodation and food facilities are available."])

    def test_checker_notices_damage(self):
        data = sample()
        articles, _ = read(data)

        def broken(change):
            bad = copy.deepcopy(articles)
            change(bad)
            with pymupdf.open(stream=data) as doc:
                return any(verify.check(doc, bad))

        def swap(a, old, new):
            a.highlights[0] = a.highlights[0].replace(old, new)

        self.assertFalse(broken(lambda b: None))
        self.assertTrue(broken(lambda b: swap(b[0], "19 km from ", "19 ")))        # lost words
        self.assertTrue(broken(lambda b: swap(b[0], "Located", "Located located")))  # added word
        self.assertTrue(broken(lambda b: swap(b[0], "12 km from", "from 12 km")))   # moved words
        self.assertTrue(broken(lambda b: swap(b[0], "12", "21")))
        self.assertTrue(broken(lambda b: b[0].highlights.pop()))

        def merge(b):                                # a temple swallowed by the one before
            b[0].pages += b[1].pages
            b.pop()
        self.assertTrue(broken(merge))

    def test_word_file_is_read_back(self):
        art = {"index": 0, "number": "1", "title": "A", "paragraphs": ["One two."],
               "highlights": ["Three."], "links": ["https://example.com/x"]}
        builder._check_docx(builder.build_docx(art), art)
        with self.assertRaises(builder.TextMismatch):
            builder._check_docx(builder.build_docx(art), {**art, "paragraphs": ["One."]})

    def test_zip_is_refused_until_problems_are_accepted(self):
        client = webapp.app.test_client()
        data = client.post("/api/extract", data={"pdf": (io.BytesIO(sample()), "a.pdf")}).get_json()
        url = f"/api/job/{data['job']}/zip"
        self.assertEqual(client.post(url, json=data).status_code, 200)
        webapp.JOBS[data["job"]]["problems"][0] = ["x"]
        self.assertEqual(client.post(url, json=data).status_code, 409)
        ok = client.post(url, json={**data, "accept_problems": True})
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(ok.data)).namelist()), 4)

    def test_photos_can_be_added_and_removed(self):
        client = webapp.app.test_client()
        data = client.post("/api/extract", data={"pdf": (io.BytesIO(sample()), "a.pdf")}).get_json()
        url = f"/api/job/{data['job']}"

        def add(content, art=0):
            return client.post(f"{url}/image/{art}", data={"photo": (io.BytesIO(content), "p.png")})

        pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 9, 9))
        pix.clear_with(200)
        png, jpg = pix.tobytes("png"), pix.tobytes("jpg")
        self.assertEqual([add(png).get_json()["id"], add(jpg).get_json()["id"]], [0, 1])
        self.assertEqual(client.get(f"{url}/image/0/1").data, jpg)
        self.assertEqual(add(b"not a photo").status_code, 400)
        self.assertEqual(add(png, art=9).status_code, 404)
        data["articles"][0]["images"] = [1]          # first photo removed again
        data["articles"][1]["images"] = []
        z = zipfile.ZipFile(io.BytesIO(client.post(f"{url}/zip", json=data).data))
        photos = [n for n in z.namelist() if n.endswith((".jpg", ".png"))]
        self.assertEqual(photos, ["401-Sree 401 Temple/401-Sree 401 Temple_1.jpg"])
        self.assertEqual(z.read(photos[0]), jpg)


if __name__ == "__main__":
    unittest.main()
