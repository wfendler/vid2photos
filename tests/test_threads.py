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

    def resolve(self, url, final, posts):
        with patch.object(app.urllib.request,'urlopen') as request:
            response=request.return_value.__enter__.return_value
            response.geturl.return_value=final
            response.read.return_value=self.page(posts).encode()
            return app.resolve_threads(url), request.call_args.args[0].full_url

    def test_app_share_link_follows_redirect_to_exact_post(self):
        posts=[self.post('other'), self.post('target','https://video.fbcdn.net/right.mp4')]
        for url in ['https://www.threads.com/share/BAexample1/', 'https://www.threads.com/share/_example_2?x=y',
                    'https://threads.net/share/BA-example']:
            with self.subTest(url=url):
                media, requested = self.resolve(
                    url, 'https://www.threads.com/@example/post/target?xmt=tracking&slof=1', posts)
                self.assertEqual(media,'https://video.fbcdn.net/right.mp4')
                self.assertTrue(requested.startswith('https://www.threads.com/share/'))
                self.assertNotIn('?', requested)

    def test_share_link_not_leading_to_post(self):
        for final in ['https://www.threads.com/share/BAexample1/', 'https://www.threads.com/@example',
                      'https://evil.example/@example/post/target', 'http://www.threads.com/@example/post/target']:
            with self.subTest(final=final), self.assertRaisesRegex(RuntimeError,'did not lead to a post'):
                self.resolve('https://www.threads.com/share/BAexample1/', final, [self.post('target')])

    def test_profile_rejected_without_request(self):
        with patch.object(app.urllib.request,'urlopen') as request:
            with self.assertRaisesRegex(RuntimeError,'not a post link(.|\n)*threads.com/@example'):
                app.resolve_threads('https://www.threads.com/@example?xmt=tracking')
            request.assert_not_called()

    def test_post_link_with_slug_or_media_segment(self):
        for tail in ['', '/', '/media', '/words-from-the-post/']:
            url='https://www.threads.com/@example/post/target'+tail
            with self.subTest(url=url):
                self.assertEqual(self.resolve(url, url, [self.post('target')])[0],
                                 'https://video.cdninstagram.com/example.mp4')
