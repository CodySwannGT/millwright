import tempfile
import unittest

import booking
import checkout


class Product(unittest.TestCase):
    def setUp(self):
        path = tempfile.TemporaryDirectory()
        self.addCleanup(path.cleanup)
        self.db = path.name + '/store'
        booking.init(self.db)
        checkout.init(self.db)

    def test_slot(self):
        self.assertEqual(booking.appointment(self.db, 'one', 'status')['slot'], 14)

    def test_order(self):
        self.assertEqual(checkout.checkout(self.db, 'one', [1, 2], 'timeout'), 203)
        self.assertEqual(checkout.checkout(self.db, 'one', [2, 1]), 203)
        self.assertEqual(checkout.checkout(self.db, 'two', [1, 3], 'decline'), 'declined')
