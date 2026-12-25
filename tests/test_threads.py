import json
import unittest
from unittest.mock import patch
import vid2photos as app

class ThreadsTests(unittest.TestCase):
    def page(self, posts):
        return '<script data-sjs type="application/json">' + json.dumps(posts) + '</script>'

    def post(self, code, url='https://video.cdninstagram.com/example.mp4'):
        return {'code': code, 'media_type': 2, 'video_versions': [{'url':url,'height':720}]}

    def test_exact_post_not_recommendation(self):
        s=self.page([self.post('other'), self.post('target','https://video.fbcdn.net/right.mp4')])
        self.assertEqual(app.threads_media(s,'target'),'https://video.fbcdn.net/right.mp4')

    def test_unavailable_quote_not_recommendation(self):
        s=self.page([self.post('other'), {'code':'target','media_type':19,'video_versions':None}])
        with self.assertRaisesRegex(RuntimeError,'original video post'):
            app.threads_media(s,'target')

    def test_missing_target(self):
        with self.assertRaisesRegex(RuntimeError,'no unrelated'):
            app.threads_media(self.page([self.post('other')]),'target')

    def test_untrusted_media_rejected(self):
        for url in ['http://video.fbcdn.net/a.mp4','https://fbcdn.net.evil.example/a.mp4','http://127.0.0.1/a.mp4']:
            with self.assertRaises(RuntimeError):
                app.threads_media(self.page([self.post('target',url)]),'target')

    def test_other_sites_unchanged(self):
        with patch.object(app.urllib.request,'urlopen') as request:
            url='https://www.youtube.com/watch?v=example'
            self.assertEqual(app.resolve_threads(url),url)
            request.assert_not_called()

    def test_threads_query_removed(self):
        with patch.object(app.urllib.request,'urlopen') as request:
            request.return_value.__enter__.return_value.read.return_value=self.page([self.post('target')]).encode()
            app.resolve_threads('https://www.threads.net/@example/post/target?tracking=value')
            self.assertEqual(request.call_args.args[0].full_url,'https://www.threads.com/@example/post/target')

    def test_carousel(self):
        s=self.page([{'code':'target','media_type':8,'carousel_media':[self.post('item')]}])
        self.assertEqual(app.threads_media(s,'target'),'https://video.cdninstagram.com/example.mp4')
