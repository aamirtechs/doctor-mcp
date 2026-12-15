# Vendored audit engines

The files in `tools/` are byte-identical copies of the single-file CLIs
from their home repositories. They are never edited here. To update one,
copy the new version of the module from its home repo over the file in
`tools/` and run the test suite.

| Vendored file | Source repo | Repo head when vendored |
| --- | --- | --- |
| `tools/carrier_safety_doctor.py` | https://github.com/aamirtechs/carrier-safety-doctor | `1dab394e070b496804404575cc8a0a950146dd42` |
| `tools/support_queue_doctor.py` | https://github.com/aamirtechs/support-queue-doctor | `a6cdc76523e2ac8d26a56f7dbd03bfa629e5893b` |
| `tools/zendesk_sla_doctor.py` | https://github.com/aamirtechs/zendesk-sla-doctor | `d514e8da218134d98be08e6d01897a604c8d395f` |
| `tools/zendesk_organization_doctor.py` | https://github.com/aamirtechs/zendesk-organization-doctor | `60ee7ec14bbb8ac12282d4d047bad7acce0f0cc1` |
| `tools/truck_hos_doctor.py` | https://github.com/aamirtechs/truck-hos-doctor | `15a2f9473d012930b7e43975a2a563146dc73406` |
| `tools/woo_attribute_doctor.py` | https://github.com/aamirtechs/woo-attribute-doctor | `2cd9b10c135ba462b5f04293a7def6d197a273b9` |
| `tools/woo_review_doctor.py` | https://github.com/aamirtechs/woo-review-doctor | `a1951213db2bca35a66d55c543de4f4f141b4064` |
| `tools/wp_role_doctor.py` | https://github.com/aamirtechs/wp-role-doctor | `80a0a34061d4f0ecf90f791fa95f94c2066289e3` |
| `tools/broker_credit_doctor.py` | https://github.com/aamirtechs/broker-credit-doctor | `d71fe4bbb257b3cc1b78edc87a14767cbea0ff85` |
| `tools/broker_quickpay_doctor.py` | https://github.com/aamirtechs/broker-quickpay-doctor | `e684747741947f57c5a1399c58b8641a9ac9198f` |
| `tools/carrier_insurance_doctor.py` | https://github.com/aamirtechs/carrier-insurance-doctor | `51d495a1070c7fac6decb0a4c0953f5f5e3cc822` |
| `tools/carrier_onboarding_doctor.py` | https://github.com/aamirtechs/carrier-onboarding-doctor | `7b765503283f3ae7e2c140bb2fe8aa7aacec913e` |
| `tools/chat_transcript_doctor.py` | https://github.com/aamirtechs/chat-transcript-doctor | `962c7c11e1cbea9b9a5f658917f3a7a3bfe9a71d` |
| `tools/csv_data_doctor.py` | https://github.com/aamirtechs/csv-data-doctor | `2d64f9b9f4e344d3786e2939f7988d4a8f6f25ea` |
| `tools/dispatch_schedule_doctor.py` | https://github.com/aamirtechs/dispatch-schedule-doctor | `a7e4d5d9dd9b036782a1bf714a5ce3b23141c18d` |
| `tools/driver_qualification_doctor.py` | https://github.com/aamirtechs/driver-qualification-doctor | `cc901afa56199b07c4f4fdf62f23886de753103e` |
| `tools/etsy_listing_doctor.py` | https://github.com/aamirtechs/etsy-listing-doctor | `22b542340f57155bd5b43c0da4294bf4e6afb0ee` |
| `tools/freshdesk_ticket_doctor.py` | https://github.com/aamirtechs/freshdesk-ticket-doctor | `ae971ee911a6a42c939dba727433343133150f73` |
| `tools/google_ads_spend_doctor.py` | https://github.com/aamirtechs/google-ads-spend-doctor | `ed8cd2d162f2c412c6344a7bc4ffc48d0bf94ea4` |
| `tools/ifta_fuel_doctor.py` | https://github.com/aamirtechs/ifta-fuel-doctor | `c35f1ea88e7d524561a4788d639dd371cff166a9` |
| `tools/fuel_card_doctor.py` | https://github.com/aamirtechs/fuel-card-doctor | `df103b74f75090e5cb963d43d579ad9ecec38255` |
| `tools/fuel_tax_doctor.py` | https://github.com/aamirtechs/fuel-tax-doctor | `1af26165195d1991a2e76e7e0f3235a9bd0c1e6d` |
| `tools/klaviyo_list_doctor.py` | https://github.com/aamirtechs/klaviyo-list-doctor | `88626e68a77c0d07e4186838df4b533a25811e51` |
| `tools/livechat_rating_doctor.py` | https://github.com/aamirtechs/livechat-rating-doctor | `ce7d89e3b4e1ef771e50e2fc547cef1fc780f2b7` |
| `tools/load_board_doctor.py` | https://github.com/aamirtechs/load-board-doctor | `9007a14f1d9c7d1d6f7b1c78ad8bb228af845bd7` |
| `tools/merchant_feed_doctor.py` | https://github.com/aamirtechs/merchant-feed-doctor | `85d7b5aa27b700144e1f39a46884ecbb7eb1f469` |
| `tools/shopify_customer_doctor.py` | https://github.com/aamirtechs/shopify-customer-doctor | `0af46e57b5678790317e41bae274d277e463cbfc` |
| `tools/shopify_order_doctor.py` | https://github.com/aamirtechs/shopify-order-doctor | `68ec624444889b9ccf250242db8c5e5e8c7a1c4e` |
| `tools/shopify_product_doctor.py` | https://github.com/aamirtechs/shopify-product-doctor | `847943dae6ac4f60f58a14232229b39cee1a283b` |
| `tools/stripe_payout_doctor.py` | https://github.com/aamirtechs/stripe-payout-doctor | `42db546b6131c88e6b116bec186e091d7731e332` |
| `tools/support_agent_doctor.py` | https://github.com/aamirtechs/support-agent-doctor | `05ed12c773b356edb1d12e78ed269856830d8540` |
| `tools/support_csat_doctor.py` | https://github.com/aamirtechs/support-csat-doctor | `752d7e5771d1e6fa135a6e5b28868a273ccbd416` |
| `tools/support_escalation_doctor.py` | https://github.com/aamirtechs/support-escalation-doctor | `d7a030189f7864a2be1152f91b3e4aa6bb666083` |
| `tools/support_handoff_doctor.py` | https://github.com/aamirtechs/support-handoff-doctor | `384d389065dc2c20280bf92b17dcf71e0964b19e` |
| `tools/support_knowledge_doctor.py` | https://github.com/aamirtechs/support-knowledge-doctor | `7baa068db550823f1afaa0d3619ce181ae3ee30e` |
| `tools/ticket_tag_doctor.py` | https://github.com/aamirtechs/ticket-tag-doctor | `19bcf8e9292bdbd7aab3b540236901efdd6f0672` |
| `tools/truck_detention_doctor.py` | https://github.com/aamirtechs/truck-detention-doctor | `1bd85ad1b3a0e08ead4340c2c0b711e687a5a934` |
| `tools/truck_inspection_doctor.py` | https://github.com/aamirtechs/truck-inspection-doctor | `3b40d7ceef889c1fe511556c9ad93c5520c96aad` |
| `tools/truck_maintenance_doctor.py` | https://github.com/aamirtechs/truck-maintenance-doctor | `f95a63be9107cb550de34f481f892a78ea0cce46` |
| `tools/truck_toll_doctor.py` | https://github.com/aamirtechs/truck-toll-doctor | `a52781334510e40f94743c0c6a7cb5b05d68c01b` |
| `tools/woo_abandoned_cart_doctor.py` | https://github.com/aamirtechs/woo-abandoned-cart-doctor | `f942a97bb493c4fe733ddc9e66c8d97e77540f10` |
| `tools/woo_coupon_doctor.py` | https://github.com/aamirtechs/woo-coupon-doctor | `352dcf21ac596cb687390559905d22a45dc4dab0` |
| `tools/woo_customer_doctor.py` | https://github.com/aamirtechs/woo-customer-doctor | `baf050d342fb3f8309ae042605a2cd8b00e964bb` |
| `tools/woo_inventory_doctor.py` | https://github.com/aamirtechs/woo-inventory-doctor | `81f5058b29c21e787ca45af8347ad7110fbf9a11` |
| `tools/woo_order_doctor.py` | https://github.com/aamirtechs/woo-order-doctor | `2bca5735e5b3442dadfc3efb1d5a42d5f4febd30` |
| `tools/woo_payment_doctor.py` | https://github.com/aamirtechs/woo-payment-doctor | `647ab2d0bf99794a8943c1bacea260ffd09bf978` |
| `tools/woo_product_doctor.py` | https://github.com/aamirtechs/woo-product-doctor | `f5ddbe0acc122d957aec7c469617a32c3763add6` |
| `tools/woo_refund_doctor.py` | https://github.com/aamirtechs/woo-refund-doctor | `85b2406c9caebd09a07f0435fa1071f6722f83a8` |
| `tools/woo_shipping_doctor.py` | https://github.com/aamirtechs/woo-shipping-doctor | `9f8b58008dfb983e1e2133c10ffebc83a8aa80d5` |
| `tools/woo_subscription_doctor.py` | https://github.com/aamirtechs/woo-subscription-doctor | `da50d5283df35c2e09d70b9333a5628987228b3e` |
| `tools/woo_tax_doctor.py` | https://github.com/aamirtechs/woo-tax-doctor | `bd8fdc87ce515af7ea80bc6038a26b4b7637729b` |
| `tools/woo_variation_doctor.py` | https://github.com/aamirtechs/woo-variation-doctor | `f44a75bb39019abab44c224a9883707189d49b44` |
| `tools/woo_webhook_doctor.py` | https://github.com/aamirtechs/woo-webhook-doctor | `bd07cd61364aa46453e7ebbe46448470732bf31d` |
| `tools/wp_autoload_doctor.py` | https://github.com/aamirtechs/wp-autoload-doctor | `079b6b78eda9b9bd0763da7d5dc615b13d11f34f` |
| `tools/wp_comment_doctor.py` | https://github.com/aamirtechs/wp-comment-doctor | `67be981f4e0c3cbab569833e7c6890053897fa77` |
| `tools/wp_database_doctor.py` | https://github.com/aamirtechs/wp-database-doctor | `d826f956de30c8880a7361b20846d9bbc2f8e0ac` |
| `tools/wp_form_doctor.py` | https://github.com/aamirtechs/wp-form-doctor | `bbc43578b8086ddbd6c03879d8cc281c0745c5c5` |
| `tools/wp_login_doctor.py` | https://github.com/aamirtechs/wp-login-doctor | `19a8210064510ef38c64a204e2968abf8cdf05d8` |
| `tools/wp_media_doctor.py` | https://github.com/aamirtechs/wp-media-doctor | `5ebdea7a18688c3767eab0b64358e8a974b6c679` |
| `tools/wp_multisite_doctor.py` | https://github.com/aamirtechs/wp-multisite-doctor | `bb8203095513006a5980a5560ba449ed35bb4da1` |
| `tools/wp_plugin_audit_doctor.py` | https://github.com/aamirtechs/wp-plugin-audit-doctor | `4719e0cba0e867c1fe50c44720147d25e0ccc2be` |
| `tools/wp_post_doctor.py` | https://github.com/aamirtechs/wp-post-doctor | `1ac75436576694627048e0ce38853305e78fbfe0` |
| `tools/wp_post_schedule_doctor.py` | https://github.com/aamirtechs/wp-post-schedule-doctor | `16fcfd193b7283665174fb619e3e1815574852e6` |
| `tools/wp_redirect_doctor.py` | https://github.com/aamirtechs/wp-redirect-doctor | `44a63352e2e83457383824d6a8a40f434a46b139` |
| `tools/wp_revision_doctor.py` | https://github.com/aamirtechs/wp-revision-doctor | `48deb4ba151302b69680c4f233dc61eb13dda03f` |
| `tools/wp_seo_doctor.py` | https://github.com/aamirtechs/wp-seo-doctor | `35739a822410eaa34468b852e73574c318087da2` |
| `tools/wp_taxonomy_doctor.py` | https://github.com/aamirtechs/wp-taxonomy-doctor | `f92d3e20d04514416f2cb3e204cf66a0a98372b2` |
| `tools/wp_theme_doctor.py` | https://github.com/aamirtechs/wp-theme-doctor | `0f8458ee13cfd7029585968e69c290934b208489` |
| `tools/wp_user_doctor.py` | https://github.com/aamirtechs/wp-user-doctor | `6aa3b69d58ecec446cb34e110e6c9419ef818e73` |
| `tools/zendesk_csat_doctor.py` | https://github.com/aamirtechs/zendesk-csat-doctor | `75180be9275af9b31659fa7032fb2d6e8da1cb60` |
| `tools/zendesk_field_doctor.py` | https://github.com/aamirtechs/zendesk-field-doctor | `0205b5cdced7d51ff74a1b325d46fcc9b77f31c8` |
| `tools/zendesk_group_doctor.py` | https://github.com/aamirtechs/zendesk-group-doctor | `fbf8208f2583369e39d3fc794d4412c5b9fa59d1` |
| `tools/zendesk_macro_doctor.py` | https://github.com/aamirtechs/zendesk-macro-doctor | `c886b7156344f231b2b09f1f511e41b3079d4829` |
| `tools/zendesk_ticket_doctor.py` | https://github.com/aamirtechs/zendesk-ticket-doctor | `872ac31eae265eba8c8754c816091c62c10539cb` |
| `tools/zendesk_trigger_doctor.py` | https://github.com/aamirtechs/zendesk-trigger-doctor | `45df88b39d651fd245f46a67db003e4150f26dcc` |
| `tools/zendesk_user_doctor.py` | https://github.com/aamirtechs/zendesk-user-doctor | `2810a2cc5be24185f0fa06b57377ff0b6a9c36c4` |
| `tools/zendesk_view_doctor.py` | https://github.com/aamirtechs/zendesk-view-doctor | `e6326a8ff62a79c8adda4fc33b8971a03199e2eb` |

The first fifty-one engines were vendored on 2026-12-08. The ten engines added in 1.2.0 (broker-quickpay, livechat-rating, support-handoff, woo-webhook, wp-autoload, wp-revision, wp-theme, zendesk-field, zendesk-trigger, and zendesk-view) were vendored on 2026-12-11 from fresh clones of the live repos. The eight engines added in 1.3.0 (merchant-feed, shopify-product, wp-database, wp-login, wp-taxonomy, zendesk-csat, zendesk-group, and zendesk-ticket) were vendored on 2026-12-11 from fresh clones of the live repos. The four engines added in 1.4.0 (etsy-listing, freshdesk-ticket, shopify-customer, and shopify-order) were vendored on 2026-12-13 from fresh clones of the live repos. The two engines added in 1.5.0 (ifta-fuel and stripe-payout) were vendored on 2026-12-14, verified byte-identical to fresh clones of the live repos at the heads above. The two engines added in 1.6.0 (google-ads-spend and klaviyo-list) were vendored on 2026-12-15, verified byte-identical to fresh clones of the live repos at the heads above. The head commits above are the source repos'
`main` heads at vendoring time, recorded with `git ls-remote`. A source
repo may have moved since; the copy in `tools/` is the version this
server runs until it is refreshed.
