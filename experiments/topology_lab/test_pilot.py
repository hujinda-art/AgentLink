import itertools
import unittest

from .cases import audit, dataset, grade, LINKS
from .wire import channels


class PilotTests(unittest.TestCase):
    def test_audit(self):
        self.assertEqual(audit([[4,10,1,31],[4,10,2,16]]),[50,2,4])
        result = {k:audit(v) for k,v in dataset(24)[1]['A'].items()}
        result['total'] = [sum(col) for col in zip(*result.values())]
        self.assertEqual(sum(grade(24,result).values()),100)
        result['1'] = [510,False,0]
        self.assertEqual(sum(grade(24,result).values()),93)

    def test_shipping(self):
        legal = []
        for x in itertools.product(range(9),range(13),range(9),range(12)):
            a,b,c,d = x
            cost = 2*a+6*b+5*c+3*d
            if a+c==11 and b+d==13 and a+b<=14 and c+d<=12 and cost<=103:
                legal.append((cost,x))
        self.assertEqual(min(legal),(82,(8,4,3,9)))
        answer = dict(ship=[8,4,3,9],cost=82,codes=['BP74','CN31','DV85','EX63'])
        self.assertEqual(sum(grade(25,answer).values()),100)
        answer['ship']=[9,3,2,10]
        self.assertEqual(grade(25,answer)['limits'],0)
        self.assertEqual(grade(25,answer)['optimal'],0)

    def test_revision(self):
        draft = dict(plan=[16,10,4],cost=130,revision='V0')
        revised = dict(plan=[6,13,11],cost=171,revision='K82')
        self.assertEqual(sum(grade(26,revised,draft).values()),100)
        self.assertEqual(sum(grade(26,draft,draft).values()),30)
        for exp in (24,25,26):
            self.assertEqual(sum(grade(exp,None).values()),0)

    def test_transport(self):
        for topology, edges in LINKS.items():
            with self.subTest(topology=topology), channels(topology,lambda *a,**kw: None) as send:
                for u,v in edges:
                    self.assertEqual(send(u,v,'甲'),'甲')
                    self.assertEqual(send(v,u,'乙'),'乙')
                if topology!='graph':
                    with self.assertRaises(AssertionError):
                        send('B','E','不得越边')
