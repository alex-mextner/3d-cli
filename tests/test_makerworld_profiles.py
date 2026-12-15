import unittest
from unittest.mock import patch
from marketplaces import makerworld
from marketplaces.base import MarketplaceError
from errors import UsageError

URL="https://makerworld.com/ru/models/2720125-cat-key-rack#profileId-3013170"
class Profiles(unittest.TestCase):
 def parser(self):
  self.assertTrue(hasattr(makerworld,"profile_from_url"),"selected 3MF profile is not supported")
  return makerworld.profile_from_url
 def test_selected_profile_is_preserved(self):
  self.assertEqual(self.parser()(URL),"3013170")
 def test_raw_model_url_has_no_profile(self):
  self.assertIsNone(self.parser()(URL.split("#")[0]))
 def test_malformed_profile_is_refused(self):
  for suffix in ["profileId-0","profileId-nope","profileId-1/other"]:
   with self.assertRaises(UsageError):self.parser()(URL.split("#")[0]+"#"+suffix)
 def model(self):
  return makerworld.parse_model({"id":2720125,"title":"test","paidSetting":{"isPaid":False},"designExtension":{"model_files":[]}})
 def loader(self):
  self.assertTrue(hasattr(makerworld,"profile_download_links"),"3MF download route missing")
  return makerworld.profile_download_links
 def test_authenticated_profile_uses_exact_endpoint(self):
  loader=self.loader()
  with patch.object(makerworld.credentials,"makerworld_token",return_value="fixture-token"),patch.object(makerworld,"_get",side_effect=[{"instances":[{"id":3013170}]},{"name":"cats.3mf","url":"https://example.test/cats.3mf"}]) as get:
   links=loader(self.model(),"3013170")
   self.assertEqual(links[0][0].name,"cats.3mf")
   self.assertEqual(get.call_args.args[0],"/api/v1/design-service/instance/3013170/f3mf?type=download")
   self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],"Bearer fixture-token")
 def test_profile_must_belong_to_design(self):
  loader=self.loader()
  with patch.object(makerworld.credentials,"makerworld_token",return_value="fixture-token"),patch.object(makerworld,"_get",return_value={"instances":[{"id":99}]}) as get:
   with self.assertRaises(MarketplaceError):loader(self.model(),"3013170")
   self.assertEqual(get.call_count,1)
 def test_missing_credentials_never_calls_endpoint(self):
  loader=self.loader()
  with patch.object(makerworld.credentials,"makerworld_token",side_effect=MarketplaceError("makerworld","auth","fixture missing auth")),patch.object(makerworld,"_get") as get:
   with self.assertRaises(MarketplaceError):loader(self.model(),"3013170")
   get.assert_not_called()
if __name__=="__main__":unittest.main()
