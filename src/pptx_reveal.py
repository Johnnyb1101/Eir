"""PowerPoint's native main sequence for ordered on-click Appear effects."""

from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls


def _appear(shape_id, first_id):
    # PowerPoint uses an indefinite outer start condition for each manual advance.
    return f"""
        <p:par><p:cTn id="{first_id}" fill="hold">
          <p:stCondLst><p:cond delay="indefinite"/></p:stCondLst>
          <p:childTnLst><p:par><p:cTn id="{first_id + 1}" fill="hold">
            <p:stCondLst><p:cond delay="0"/></p:stCondLst>
            <p:childTnLst><p:par>
              <p:cTn id="{first_id + 2}" presetID="1" presetClass="entr" presetSubtype="0"
                     fill="hold" grpId="0" nodeType="clickEffect">
                <p:stCondLst><p:cond delay="0"/></p:stCondLst>
                <p:childTnLst><p:set>
                  <p:cBhvr>
                    <p:cTn id="{first_id + 3}" dur="1" fill="hold">
                      <p:stCondLst><p:cond delay="0"/></p:stCondLst>
                    </p:cTn>
                    <p:tgtEl><p:spTgt spid="{shape_id}"/></p:tgtEl>
                    <p:attrNameLst><p:attrName>style.visibility</p:attrName></p:attrNameLst>
                  </p:cBhvr>
                  <p:to><p:strVal val="visible"/></p:to>
                </p:set></p:childTnLst>
              </p:cTn>
            </p:par></p:childTnLst>
          </p:cTn></p:par></p:childTnLst>
        </p:cTn></p:par>"""


def _timing(answer_shape_ids):
    effects = "".join(_appear(shape_id, 3 + 4 * index)
                      for index, shape_id in enumerate(answer_shape_ids))
    builds = "".join(f'<p:bldP spid="{shape_id}" grpId="0"/>' for shape_id in answer_shape_ids)
    return parse_xml(f"""
      <p:timing {nsdecls("p")}>
        <p:tnLst><p:par><p:cTn id="1" dur="indefinite" restart="never" nodeType="tmRoot">
          <p:childTnLst><p:seq concurrent="1" nextAc="seek">
            <p:cTn id="2" dur="indefinite" nodeType="mainSeq">
              <p:childTnLst>{effects}</p:childTnLst>
            </p:cTn>
            <p:prevCondLst><p:cond evt="onPrev" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:prevCondLst>
            <p:nextCondLst><p:cond evt="onNext" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:nextCondLst>
          </p:seq></p:childTnLst>
        </p:cTn></p:par></p:tnLst>
        <p:bldLst>{builds}</p:bldLst>
      </p:timing>""")


def add_reveal_timing(slide, answer_shape_ids):
    """Attach a sequence to a newly rendered slide, before any extension list."""
    slide._element.insert_element_before(_timing(answer_shape_ids), "p:extLst")


def _same_tree(actual, expected):
    # Compare qualified names, attributes and text independently of XML serialization.
    return (actual.tag == expected.tag and actual.attrib == expected.attrib
            and (actual.text or "").strip() == (expected.text or "").strip()
            and len(actual) == len(expected)
            and all(_same_tree(a, e) for a, e in zip(actual, expected, strict=True)))


def validate_reveal_timing(slide, answer_shape_ids):
    """Accept only Eir's complete ordered click sequence, or no timing on a static slide."""
    actual = slide._element.xpath("p:timing")
    if not answer_shape_ids:
        return not actual
    return len(actual) == 1 and _same_tree(actual[0], _timing(answer_shape_ids))
